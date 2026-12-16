import os
import io
import json
import time
import socket
import asyncio
import hashlib
import sqlite3
import tempfile
import warnings
import threading
from contextlib import contextmanager
from telethon import TelegramClient
from telethon.network.connection import ConnectionTcpMTProxyRandomizedIntermediate
from telethon.tl.types import DocumentAttributeFilename
from wsgidav.wsgidav_app import WsgiDAVApp
from wsgidav.dav_provider import DAVProvider, DAVCollection, DAVNonCollection
from wsgidav.dav_error import (
    DAVError,
    HTTP_FORBIDDEN,
    HTTP_METHOD_NOT_ALLOWED,
    HTTP_NOT_FOUND,
    HTTP_CONFLICT,
)
from cheroot import wsgi

BASE_DIR = os.path.dirname(os.path.abspath(__file__))
DB_PATH = os.environ.get("TG_DB_PATH") or os.path.join(BASE_DIR, "tg_index.db")
SESSION_NAME = os.path.join(BASE_DIR, "my_tg_drive")
CONFIG_PATH = os.path.join(BASE_DIR, "config.json")

API_ID = None
API_HASH = None
CHANNEL = None
DEFAULT_PORT = 58080
PORT = DEFAULT_PORT

CHUNK_SIZE = 1900 * 1024 * 1024
COPY_BUF = 1024 * 1024

DB_LOCK = threading.RLock()
conn = None

def init_db(db_path=None):
    global conn, DB_PATH
    path = db_path or DB_PATH
    with DB_LOCK:
        if conn is not None:
            try:
                conn.close()
            except Exception:
                pass
        conn = sqlite3.connect(path, check_same_thread=False, isolation_level=None)
        conn.execute("""
            CREATE TABLE IF NOT EXISTS items (
                path TEXT PRIMARY KEY,
                parent TEXT,
                name TEXT,
                is_dir INTEGER,
                msg_ids TEXT,
                size INTEGER,
                mtime REAL
            )
        """)
    DB_PATH = path

@contextmanager
def transaction():
    with DB_LOCK:
        conn.execute("BEGIN IMMEDIATE")
        try:
            yield conn
        except Exception:
            try:
                conn.execute("ROLLBACK")
            except Exception:
                pass
            raise
        else:
            conn.execute("COMMIT")

init_db(DB_PATH)

loop = None
client = None
channel_entity = None

def _read_config_file():
    cfg = {}
    if os.path.exists(CONFIG_PATH):
        with open(CONFIG_PATH, encoding="utf-8") as f:
            data = json.load(f)
        if isinstance(data, dict):
            cfg = data
    return cfg

def load_port():
    cfg = _read_config_file()
    val = os.environ.get("TG_PORT")
    if val in (None, ""):
        val = cfg.get("port", cfg.get("PORT"))
    if val in (None, ""):
        return DEFAULT_PORT
    try:
        port = int(val)
    except (TypeError, ValueError):
        raise RuntimeError(f"Port must be a number, got {val!r} (config.json: \"port\").")
    if not (1 <= port <= 65535):
        raise RuntimeError(f"Port {port} is out of range 1..65535.")
    return port

def _normalize_proxy_host(host):
    host = str(host or "127.0.0.1").strip()
    if host in ("", "0.0.0.0"):
        return "127.0.0.1"
    if host == "::":
        return "::1"
    return host

def _valid_proxy_secret(secret):
    if isinstance(secret, (int, float)) or not isinstance(secret, str):
        return False
    value = secret.strip()
    if not value:
        return False
    if value[:2].lower() in ("dd", "ee"):
        value = value[2:]
    try:
        return len(bytes.fromhex(value)) >= 16
    except ValueError:
        return False

def _make_proxy(host, port, secret):
    host = _normalize_proxy_host(host)
    try:
        port = int(port)
    except (TypeError, ValueError):
        raise RuntimeError(f"Proxy port must be a number, got {port!r} (config.json: \"tgws_port\").")
    if not (1 <= port <= 65535):
        raise RuntimeError(f"Proxy port {port} is out of range 1..65535.")
    if not _valid_proxy_secret(secret):
        raise RuntimeError("Invalid proxy secret: expected a 32-character hex string (tgws_secret from TG WS Proxy).")
    return {"host": host, "port": port, "secret": secret.strip()}

def load_proxy():
    cfg = _read_config_file()
    enabled = cfg.get("use_tgws_proxy", False)
    if isinstance(enabled, str):
        enabled = enabled.strip().lower() in ("true", "1", "yes", "on")
    if enabled is not True:
        return None
    port = cfg.get("tgws_port")
    secret = cfg.get("tgws_secret")
    if port in (None, "") or secret in (None, ""):
        raise RuntimeError(
            "use_tgws_proxy is enabled, but tgws_port or tgws_secret is missing. "
            "Set tgws_host, tgws_port and tgws_secret from TG WS Proxy in config.json."
        )
    return _make_proxy(cfg.get("tgws_host", "127.0.0.1"), port, secret)

def proxy_reachable(host, port, timeout=0.5):
    try:
        with socket.create_connection((host, port), timeout=timeout):
            return True
    except OSError:
        return False

def load_config():
    cfg = _read_config_file()

    def pick(env_name, *keys):
        val = os.environ.get(env_name)
        if val not in (None, ""):
            return val
        for key in keys:
            val = cfg.get(key)
            if val not in (None, ""):
                return val
        return None

    api_id = pick("TG_API_ID", "api_id", "TG_API_ID")
    api_hash = pick("TG_API_HASH", "api_hash", "TG_API_HASH")
    channel = pick("TG_CHANNEL_ID", "channel_id", "TG_CHANNEL_ID")
    if not api_id or not api_hash or not channel:
        raise RuntimeError(
            "TG_API_ID, TG_API_HASH, TG_CHANNEL_ID are not set. "
            "Set them in environment variables or in config.json next to the script "
            '("api_id", "api_hash", "channel_id").'
        )
    return int(api_id), str(api_hash), int(channel)

async def resolve_channel():
    global channel_entity
    raw = str(CHANNEL)
    target_id = int(raw[4:]) if raw.startswith("-100") else int(raw)
    try:
        channel_entity = await client.get_entity(CHANNEL)
        return
    except Exception:
        pass
    found = []
    async for dialog in client.iter_dialogs():
        ent = dialog.entity
        if getattr(ent, "id", None) in (target_id, CHANNEL):
            channel_entity = ent
            return
        if getattr(ent, "broadcast", False) or getattr(ent, "megagroup", False):
            found.append((getattr(ent, "id", 0), getattr(ent, "title", "")))
    lines = "\n".join(f"-100{i} — {t}" for i, t in found[:30])
    raise RuntimeError(
        f"Channel {CHANNEL} was not found in your chats. "
        f"Check the id or join the channel.\nYour channels:\n{lines}"
    )

async def init_tg():
    await client.start()
    await resolve_channel()
    print(f"Channel: {getattr(channel_entity, 'title', CHANNEL)}")

def connect_telegram():
    global loop, client, API_ID, API_HASH, CHANNEL, PORT
    API_ID, API_HASH, CHANNEL = load_config()
    PORT = load_port()
    proxy = load_proxy()
    if proxy is not None and not proxy_reachable(proxy["host"], proxy["port"]):
        raise RuntimeError(
            f"TG WS Proxy is not running on {proxy['host']}:{proxy['port']}. "
            "Start TG WS Proxy or check tgws_host/tgws_port in config.json."
        )
    loop = asyncio.new_event_loop()
    asyncio.set_event_loop(loop)
    if proxy is not None:
        print(f"Connecting to Telegram via TG WS Proxy {proxy['host']}:{proxy['port']}...")
        with warnings.catch_warnings():
            warnings.filterwarnings(
                "ignore",
                message="proxy argument will be ignored because python-socks is not installed",
            )
            client = TelegramClient(
                SESSION_NAME,
                API_ID,
                API_HASH,
                loop=loop,
                connection=ConnectionTcpMTProxyRandomizedIntermediate,
                proxy=(proxy["host"], proxy["port"], proxy["secret"]),
            )
    else:
        print("Connecting to Telegram...")
        client = TelegramClient(SESSION_NAME, API_ID, API_HASH, loop=loop)
    loop.run_until_complete(init_tg())

def start_tg():
    asyncio.set_event_loop(loop)
    loop.run_forever()

def run_coro(coro):
    return asyncio.run_coroutine_threadsafe(coro, loop).result()

def clean_path(path):
    return "/".join(part for part in path.split("/") if part)

def split_path(path):
    clean = clean_path(path)
    if not clean:
        return "", ""
    if "/" not in clean:
        return "", clean
    parent, name = clean.rsplit("/", 1)
    return parent, name

def parse_msg_ids(raw):
    if not raw:
        return []
    try:
        data = json.loads(raw)
    except (TypeError, ValueError):
        return []
    if not isinstance(data, list):
        return []
    return [m for m in data if isinstance(m, int) and not isinstance(m, bool)]

def unowned_locked(candidate_ids):
    if not candidate_ids:
        return []
    used = set()
    cur = conn.execute("SELECT msg_ids FROM items")
    for (raw,) in cur.fetchall():
        used.update(parse_msg_ids(raw))
    return [m for m in dict.fromkeys(candidate_ids) if m not in used]

def delete_subtree_locked(root_path):
    prefix = root_path + "/"
    rows = conn.execute(
        "SELECT msg_ids FROM items WHERE path = ? OR substr(path, 1, ?) = ?",
        (root_path, len(prefix), prefix),
    ).fetchall()
    candidates = []
    for (raw,) in rows:
        candidates.extend(parse_msg_ids(raw))
    if rows:
        conn.execute(
            "DELETE FROM items WHERE path = ? OR substr(path, 1, ?) = ?",
            (root_path, len(prefix), prefix),
        )
    return candidates

async def _delete_msgs(ids):
    for i in range(0, len(ids), 100):
        await client.delete_messages(channel_entity, ids[i:i + 100])

def delete_msgs(ids):
    ids = list(dict.fromkeys(ids))
    if not ids:
        return
    try:
        run_coro(_delete_msgs(ids))
    except Exception as e:
        print("Failed to delete messages from Telegram:", e)

async def _send_part(file_path, fname, caption):
    msg = await client.send_file(
        channel_entity,
        file=file_path,
        force_document=True,
        attributes=[DocumentAttributeFilename(fname)],
        caption=caption,
    )
    return msg.id

class ChunkedDownloadStream:

    def __init__(self, msg_ids, expected_size=None):
        self.msg_ids = list(msg_ids)
        self.expected_size = expected_size
        self.index = 0
        self.part_file = None
        self.total_read = 0
        self._finished = False
        self._closed = False

    async def _download_part(self, mid):
        try:
            msg = await client.get_messages(channel_entity, ids=mid)
        except Exception as e:
            raise IOError(f"Message {mid}: failed to fetch message ({e})") from e
        if msg is None:
            raise IOError(f"Message {mid}: not found in the channel")
        tf = tempfile.TemporaryFile()
        try:
            await client.download_media(msg, file=tf)
        except Exception as e:
            tf.close()
            raise IOError(f"Message {mid}: download error ({e})") from e
        try:
            size = tf.seek(0, os.SEEK_END)
            if size == 0:
                raise IOError(f"Message {mid}: downloaded file is empty")
            doc = getattr(msg, "document", None)
            doc_size = getattr(doc, "size", None)
            if isinstance(doc_size, int) and size != doc_size:
                raise IOError(
                    f"Message {mid}: downloaded {size} bytes out of {doc_size}"
                )
            tf.seek(0)
            return tf
        except Exception:
            tf.close()
            raise

    def _next_part(self):
        if self.index >= len(self.msg_ids):
            return None
        mid = self.msg_ids[self.index]
        self.index += 1
        return run_coro(self._download_part(mid))

    def read(self, size=-1):
        if self._closed:
            raise ValueError("Stream is closed")
        if size is None or size < 0:
            chunks = []
            while True:
                data = self.read(COPY_BUF)
                if not data:
                    break
                chunks.append(data)
            return b"".join(chunks)
        out = bytearray()
        while len(out) < size:
            if self._finished:
                break
            if self.part_file is None:
                self.part_file = self._next_part()
                if self.part_file is None:
                    self._finished = True
                    break
            data = self.part_file.read(size - len(out))
            if not data:
                self.part_file.close()
                self.part_file = None
                continue
            out.extend(data)
        data = bytes(out)
        self.total_read += len(data)
        if self._finished and not data:
            if (
                self.expected_size is not None
                and self.total_read < self.expected_size
            ):
                raise IOError(
                    f"File download is incomplete: received {self.total_read} "
                    f"of {self.expected_size} bytes"
                )
        return data

    def close(self):
        self._closed = True
        if self.part_file is not None:
            self.part_file.close()
            self.part_file = None

class ChunkedUploadStream:

    def __init__(self, path, old_msg_ids):
        self.path = path
        self.old_msg_ids = parse_msg_ids_list(old_msg_ids)
        self.temp_file = tempfile.TemporaryFile()
        self.total_size = 0
        self._closed = False

    def write(self, data):
        if self._closed:
            raise ValueError("Stream is closed")
        self.temp_file.write(data)
        self.total_size += len(data)
        return len(data)

    def close(self):
        if self._closed:
            return
        self._closed = True

        uploaded_ids = []
        saved = False
        parent, name = split_path(self.path)
        now = time.time()
        total = self.total_size

        try:
            new_ids = []
            if total > 0:
                parts = (total + CHUNK_SIZE - 1) // CHUNK_SIZE
                self.temp_file.seek(0)
                remaining = total
                for part_num in range(1, parts + 1):
                    part_size = min(CHUNK_SIZE, remaining)
                    tmp = tempfile.NamedTemporaryFile(delete=False)
                    tmp_path = tmp.name
                    tmp.close()
                    try:
                        with open(tmp_path, "wb") as out:
                            left = part_size
                            while left > 0:
                                buf = self.temp_file.read(min(COPY_BUF, left))
                                if not buf:
                                    raise IOError(
                                        f"Temporary file is shorter than expected: "
                                        f"{left} bytes missing"
                                    )
                                out.write(buf)
                                left -= len(buf)
                        if parts == 1:
                            fname = name
                            caption = self.path
                        else:
                            fname = f"{name}.part{part_num}"
                            caption = f"{self.path} (part {part_num}/{parts})"
                        mid = run_coro(_send_part(tmp_path, fname, caption))
                        uploaded_ids.append(mid)
                    finally:
                        try:
                            os.remove(tmp_path)
                        except OSError:
                            pass
                    remaining -= part_size
                new_ids = uploaded_ids

            with transaction():
                old_row = conn.execute(
                    "SELECT is_dir, msg_ids FROM items WHERE path = ?", (self.path,)
                ).fetchone()
                old_ids = []
                if old_row:
                    if old_row[0] == 1:
                        old_ids = delete_subtree_locked(self.path)
                    else:
                        old_ids = parse_msg_ids(old_row[1])
                conn.execute(
                    "INSERT OR REPLACE INTO items (path, parent, name, is_dir, msg_ids, size, mtime) "
                    "VALUES (?, ?, ?, 0, ?, ?, ?)",
                    (self.path, parent, name, json.dumps(new_ids), total, now),
                )
                old_to_delete = unowned_locked(old_ids + self.old_msg_ids)
            saved = True
            delete_msgs(old_to_delete)
        except Exception:
            if not saved and uploaded_ids:
                delete_msgs(uploaded_ids)
            raise
        finally:
            self.temp_file.close()

def parse_msg_ids_list(values):
    if not values:
        return []
    if isinstance(values, str):
        return parse_msg_ids(values)
    if not isinstance(values, (list, tuple)):
        return []
    return [m for m in values if isinstance(m, int) and not isinstance(m, bool)]

class TGFile(DAVNonCollection):
    def __init__(self, path, environ, msg_ids, size, mtime):
        super().__init__(path, environ)
        self.clean_path = clean_path(path)
        self.msg_ids = parse_msg_ids_list(msg_ids)
        self.size = size
        self.mtime = mtime

    def get_content_length(self):
        return self.size

    def get_creation_date(self):
        return self.mtime

    def get_last_modified(self):
        return self.mtime

    def get_etag(self):
        raw = ",".join(str(m) for m in self.msg_ids) + f":{self.size}"
        return hashlib.md5(raw.encode()).hexdigest()

    def support_etag(self):
        return True

    def get_content(self):
        if not self.size:
            return io.BytesIO(b"")
        if not self.msg_ids:
            raise IOError(f"File {self.clean_path}: no data in Telegram")
        return ChunkedDownloadStream(self.msg_ids, self.size)

    def begin_write(self, *, content_type=None):
        return ChunkedUploadStream(self.clean_path, self.msg_ids)

    def support_recursive_delete(self):
        return True

    def support_recursive_move(self, dest_path):
        return False

    def delete(self):
        with transaction():
            row = conn.execute(
                "SELECT msg_ids FROM items WHERE path = ?", (self.clean_path,)
            ).fetchone()
            if not row:
                return
            conn.execute("DELETE FROM items WHERE path = ?", (self.clean_path,))
            to_delete = unowned_locked(parse_msg_ids(row[0]))
        self.remove_all_locks(recursive=True)
        delete_msgs(to_delete)

    def copy_move_single(self, dest_path, *, is_move):
        dest_clean = clean_path(dest_path)
        if not dest_clean:
            raise DAVError(HTTP_FORBIDDEN)
        if dest_clean == self.clean_path:
            return
        dest_parent, dest_name = split_path(dest_clean)
        now = time.time()
        with transaction():
            src_row = conn.execute(
                "SELECT is_dir, msg_ids, size FROM items WHERE path = ?",
                (self.clean_path,),
            ).fetchone()
            if not src_row or src_row[0] == 1:
                raise DAVError(HTTP_CONFLICT)
            dest_row = conn.execute(
                "SELECT is_dir FROM items WHERE path = ?", (dest_clean,)
            ).fetchone()
            old_dest_ids = []
            if dest_row:
                if dest_row[0] == 1:
                    old_dest_ids = delete_subtree_locked(dest_clean)
                else:
                    r = conn.execute(
                        "SELECT msg_ids FROM items WHERE path = ?", (dest_clean,)
                    ).fetchone()
                    old_dest_ids = parse_msg_ids(r[0] if r else None)
                    conn.execute(
                        "DELETE FROM items WHERE path = ?", (dest_clean,)
                    )
            if is_move:
                conn.execute(
                    "UPDATE items SET path = ?, parent = ?, name = ?, mtime = ? WHERE path = ?",
                    (dest_clean, dest_parent, dest_name, now, self.clean_path),
                )
            else:
                conn.execute(
                    "INSERT INTO items (path, parent, name, is_dir, msg_ids, size, mtime) "
                    "VALUES (?, ?, ?, 0, ?, ?, ?)",
                    (
                        dest_clean,
                        dest_parent,
                        dest_name,
                        json.dumps(parse_msg_ids(src_row[1])),
                        src_row[2],
                        now,
                    ),
                )
            to_delete = unowned_locked(old_dest_ids)
        delete_msgs(to_delete)

class TGFolder(DAVCollection):
    def __init__(self, path, environ, mtime=None):
        super().__init__(path, environ)
        self.clean_path = clean_path(path)
        self.mtime = mtime or time.time()

    def get_creation_date(self):
        return self.mtime

    def get_last_modified(self):
        return self.mtime

    def get_member_names(self):
        with DB_LOCK:
            cur = conn.execute(
                "SELECT name FROM items WHERE parent = ?", (self.clean_path,)
            )
            return [row[0] for row in cur.fetchall()]

    def get_member(self, name):
        full_path = f"{self.clean_path}/{name}".strip("/")
        with DB_LOCK:
            cur = conn.execute(
                "SELECT is_dir, msg_ids, size, mtime FROM items WHERE path = ?",
                (full_path,),
            )
            row = cur.fetchone()
        if not row:
            return None
        if row[0] == 1:
            return TGFolder(f"/{full_path}", self.environ, row[3])
        return TGFile(f"/{full_path}", self.environ, parse_msg_ids(row[1]), row[2], row[3])

    def create_empty_resource(self, name):
        if not name or "/" in name:
            raise DAVError(HTTP_FORBIDDEN)
        full_path = f"{self.clean_path}/{name}".strip("/")
        now = time.time()
        with transaction():
            existing = conn.execute(
                "SELECT is_dir, msg_ids FROM items WHERE path = ?", (full_path,)
            ).fetchone()
            old_ids = []
            if existing:
                if existing[0] == 1:
                    raise DAVError(HTTP_FORBIDDEN)
                child = conn.execute(
                    "SELECT 1 FROM items WHERE parent = ? LIMIT 1", (full_path,)
                ).fetchone()
                if child:
                    raise DAVError(HTTP_FORBIDDEN)
                old_ids = parse_msg_ids(existing[1])
            conn.execute(
                "INSERT OR REPLACE INTO items (path, parent, name, is_dir, msg_ids, size, mtime) "
                "VALUES (?, ?, ?, 0, ?, 0, ?)",
                (full_path, self.clean_path, name, json.dumps([]), now),
            )
            to_delete = unowned_locked(old_ids)
        delete_msgs(to_delete)
        return TGFile(f"/{full_path}", self.environ, [], 0, now)

    def create_collection(self, name):
        if not name or "/" in name:
            raise DAVError(HTTP_FORBIDDEN)
        full_path = f"{self.clean_path}/{name}".strip("/")
        now = time.time()
        with transaction():
            existing = conn.execute(
                "SELECT is_dir FROM items WHERE path = ?", (full_path,)
            ).fetchone()
            if existing:
                if existing[0] == 0:
                    raise DAVError(HTTP_METHOD_NOT_ALLOWED)
                return
            conn.execute(
                "INSERT INTO items (path, parent, name, is_dir, msg_ids, size, mtime) "
                "VALUES (?, ?, ?, 1, ?, 0, ?)",
                (full_path, self.clean_path, name, json.dumps([]), now),
            )

    def support_recursive_delete(self):
        return True

    def support_recursive_move(self, dest_path):
        return False

    def delete(self):
        if not self.clean_path:
            raise DAVError(HTTP_FORBIDDEN)
        with transaction():
            candidates = delete_subtree_locked(self.clean_path)
            to_delete = unowned_locked(candidates)
        self.remove_all_locks(recursive=True)
        delete_msgs(to_delete)

    def copy_move_single(self, dest_path, *, is_move):
        dest_clean = clean_path(dest_path)
        if not dest_clean or dest_clean == self.clean_path:
            return
        if not self.clean_path:
            raise DAVError(HTTP_FORBIDDEN)
        if dest_clean.startswith(self.clean_path + "/"):
            raise DAVError(HTTP_FORBIDDEN)
        dest_parent, dest_name = split_path(dest_clean)
        now = time.time()
        with transaction():
            src = conn.execute(
                "SELECT 1 FROM items WHERE path = ? AND is_dir = 1", (self.clean_path,)
            ).fetchone()
            if not src:
                raise DAVError(HTTP_NOT_FOUND)
            dest_row = conn.execute(
                "SELECT is_dir FROM items WHERE path = ?", (dest_clean,)
            ).fetchone()
            old_dest_ids = []
            if dest_row:
                if dest_row[0] == 1:
                    old_dest_ids = delete_subtree_locked(dest_clean)
                else:
                    r = conn.execute(
                        "SELECT msg_ids FROM items WHERE path = ?", (dest_clean,)
                    ).fetchone()
                    old_dest_ids = parse_msg_ids(r[0] if r else None)
                    conn.execute(
                        "DELETE FROM items WHERE path = ?", (dest_clean,)
                    )
            conn.execute(
                "INSERT INTO items (path, parent, name, is_dir, msg_ids, size, mtime) "
                "VALUES (?, ?, ?, 1, ?, 0, ?)",
                (dest_clean, dest_parent, dest_name, json.dumps([]), now),
            )
            to_delete = unowned_locked(old_dest_ids)
        delete_msgs(to_delete)

class TGProvider(DAVProvider):
    def get_resource_inst(self, path, environ):
        clean = clean_path(path)
        if not clean:
            return TGFolder("/", environ)
        with DB_LOCK:
            cur = conn.execute(
                "SELECT is_dir, msg_ids, size, mtime FROM items WHERE path = ?",
                (clean,),
            )
            row = cur.fetchone()
        if not row:
            return None
        if row[0] == 1:
            return TGFolder(path, environ, row[3])
        return TGFile(path, environ, parse_msg_ids(row[1]), row[2], row[3])

    def exists(self, path, environ):
        return self.get_resource_inst(path, environ) is not None

def build_app():
    config = {
        "host": "127.0.0.1",
        "port": PORT,
        "provider_mapping": {"/": TGProvider()},
        "simple_dc": {"user_mapping": {"*": True}},
        "dir_browser": {"enable": True},
    }
    return WsgiDAVApp(config)

def main():
    connect_telegram()
    threading.Thread(target=start_tg, daemon=True).start()
    app = build_app()
    server = wsgi.Server(("127.0.0.1", PORT), app)
    print(f"TG Drive is running at http://127.0.0.1:{PORT}")
    server.start()

if __name__ == "__main__":
    main()
