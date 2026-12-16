# Telegram Cloud Drive

[Русская версия](README.ru.md)

A local cloud drive on top of Telegram. Files are stored in your private channel, and you access them from Windows Explorer over WebDAV.

## How it works

- The script `tg_drive.py` starts a WebDAV server at `http://127.0.0.1:58080`.
- Each file is uploaded to the Telegram channel as a document.
- Large files are split into parts of 1900 MiB (`name.part1`, `name.part2`, ...). This works around the Telegram limit of 2 GB per file. On download, the parts are joined back into one file in order.
- Folders and the folder tree are stored in SQLite (`tg_index.db`), not in Telegram.
- If one file is copied several times, all copies point to the same messages. A message is deleted from Telegram only when no database row points to it anymore.
- Download is streamed part by part as the file is read, so a large file is not held in memory in full.
- The Telegram session is saved in `my_tg_drive.session`. After the first login, no new code is needed.

## Disclaimer and limitation of liability

This project is provided "as is", without any warranty of any kind, express or implied, including but not limited to warranties of merchantability, fitness for a particular purpose and non-infringement. Use it at your own risk.

To the maximum extent permitted by applicable law, the authors and contributors are not liable for any direct, indirect, incidental, special, consequential or other damages, including but not limited to loss of data or files, account or channel restrictions, bans or deletion, service interruptions, device damage, or any other loss arising from the use of or inability to use this project.

This project is not affiliated with, sponsored by or endorsed by Telegram. Telegram is a separate service with its own terms of service and privacy policy. You are solely responsible for complying with them and with all laws and regulations that apply to you.

You are solely responsible for your API credentials, session files, config and the content you upload. Do not publish `config.json`, `my_tg_drive.session` or `tg_index.db`. Keep backups of important files: the authors do not guarantee that data stored through this tool will remain available or recoverable.

This disclaimer does not exclude or limit liability where it cannot be excluded or limited by law.

## Requirements

- Windows, Python 3.9+.
- Packages: `pip install -r requirements.txt`
- Your own Telegram account and a private channel that you are a member of (a bot or another account will not get access).

## Configuration

The script reads settings from environment variables or from `config.json` next to the script. Environment variables override the file.

Variables:

- `TG_API_ID` — API ID of your Telegram app.
- `TG_API_HASH` — API Hash of your Telegram app.
- `TG_CHANNEL_ID` — channel id in the form `-100...`.
- `TG_PORT` — WebDAV server port (optional, default 58080).

The `config.json` file (see `config.example.json` — copy it to `config.json` and put your own values):

```json
{
  "api_id": 123456,
  "api_hash": "your_api_hash",
  "channel_id": -1000000000000,
  "port": 58080,
  "use_tgws_proxy": false,
  "tgws_host": "127.0.0.1",
  "tgws_port": 1443,
  "tgws_secret": "your_tgws_proxy_secret"
}
```

The `port` field is optional. If it is missing, port 58080 is used. If you change the port, connect the drive in Explorer by the new address, for example `http://127.0.0.1:58081`.

## Working without a VPN via TG WS Proxy

The script can connect to Telegram through the local [TG WS Proxy](https://github.com/Flowseal/tg-ws-proxy) (MTProto over WebSocket). No VPN is needed.

1. Install and start TG WS Proxy.
2. In `config.json`, set `"use_tgws_proxy": true` and enter the values from TG WS Proxy (shown in its settings or log):
   - `tgws_host` — proxy host, usually `127.0.0.1`;
   - `tgws_port` — proxy port, for example `1443` or your custom port;
   - `tgws_secret` — the `secret` value from TG WS Proxy (32 hex characters).
3. Start the drive. If TG WS Proxy is not running, the script exits with a clear error.

With `"use_tgws_proxy": false` (or without this field), the proxy is not used and the script connects directly.

You can get your own `api_id` and `api_hash` at https://my.telegram.org (section API development tools). `channel_id` is the channel id you can see in a link like `https://web.telegram.org/a/#-100...` or in your chat list.

Do not publish `config.json`, `my_tg_drive.session` or `tg_index.db` in public repositories: they contain secrets and the file index.

## Run

1. Run `start.bat` (or `python tg_drive.py`).
2. On the first run, type your phone number, the code from Telegram and your password (if enabled) in the console.
3. Wait for the lines `Channel: <channel name>` and `TG Drive is running at http://127.0.0.1:58080`.

The script checks that the channel is accessible. If the id is wrong, it prints a list of your channels with their ids — put the right one into `channel_id`.

## Connect in Windows Explorer

1. Open "This PC" → "Map network drive" (or right-click → "Map network drive").
2. Enter the path `http://127.0.0.1:58080`.
3. Done: folders and files are available like a normal drive.

### If Explorer cannot upload a large file

The built-in Windows WebDAV client limits file sizes. Its default limit is usually about 50 MB; it can be raised to the DWORD maximum of 4,294,967,295 bytes. Run PowerShell as Administrator and execute:

```powershell
New-ItemProperty -Path 'HKLM:\SYSTEM\CurrentControlSet\Services\WebClient\Parameters' -Name FileSizeLimitInBytes -PropertyType DWord -Value 4294967295 -Force
```

Restart Windows to apply the setting. A file exactly 4 GiB (4,294,967,296 bytes) or larger still exceeds the WebClient limit; use another WebDAV client or upload separate smaller files.

If the server log shows `PUT ... length=0`, Windows did not send the file contents. TG Drive splits files only after receiving the data, so it cannot work around the Windows client limit.

You can also open the address in a browser — there is a simple page with the file list.

## Project files

- `tg_drive.py` — main script.
- `start.bat` — launcher for Windows.
- `config.json` — settings and secrets (local only, not for publishing; listed in `.gitignore`).
- `config.example.json` — config template.
- `requirements.txt` — package list.
- `LICENSE` — MIT license (includes the "as is" warranty disclaimer).
- `tg_index.db` — index database (created automatically).
- `my_tg_drive.session` — Telegram session (created after login).
