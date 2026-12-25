"""Access to the tablet's document store, over SFTP or in a local mock folder."""

from __future__ import annotations

import json
import os
import posixpath
import re
import stat
import time
import uuid
from collections.abc import Iterator
from contextlib import AbstractContextManager, contextmanager, nullcontext
from pathlib import Path
from typing import Any, Protocol

import paramiko

XOCHITL_DIR = "/home/root/.local/share/remarkable/xochitl"
_UUID = re.compile(r"[0-9a-fA-F]{8}(-[0-9a-fA-F]{4}){3}-[0-9a-fA-F]{12}")


class TabletError(RuntimeError):
    """The tablet, or a document on it, could not be used."""


class Store(Protocol):
    """Files under the xochitl directory, addressed by relative path."""

    def names(self) -> list[str]: ...
    def read(self, path: str) -> bytes | None: ...
    def write(self, path: str, data: bytes) -> None: ...
    def restart_ui(self) -> None: ...
    def ui_stopped(self) -> AbstractContextManager[None]: ...


class LocalStore:
    def __init__(self, root: Path):
        if not root.is_dir():
            raise TabletError(f"RM_MOCK_DIR is not a folder: {root}")
        self.root = root

    def names(self) -> list[str]:
        return [p.name for p in self.root.iterdir()]

    def read(self, path: str) -> bytes | None:
        try:
            return (self.root / path).read_bytes()
        except FileNotFoundError:
            return None

    def write(self, path: str, data: bytes) -> None:
        target = self.root / path
        target.parent.mkdir(exist_ok=True)
        temp = target.with_name(target.name + ".rm-design-tmp")
        temp.write_bytes(data)
        temp.replace(target)

    def restart_ui(self) -> None:
        pass

    def ui_stopped(self) -> AbstractContextManager[None]:
        return nullcontext()


class SftpStore:
    def __init__(self, client: paramiko.SSHClient, root: str = XOCHITL_DIR):
        self.client, self.root = client, root
        self.sftp = client.open_sftp()

    def names(self) -> list[str]:
        return self.sftp.listdir(self.root)

    def read(self, path: str) -> bytes | None:
        try:
            with self.sftp.open(posixpath.join(self.root, path), "rb") as f:
                f.prefetch()
                return f.read()
        except FileNotFoundError:
            return None

    def write(self, path: str, data: bytes) -> None:
        target = posixpath.join(self.root, path)
        try:
            self.sftp.stat(posixpath.dirname(target))
        except FileNotFoundError:
            self.sftp.mkdir(posixpath.dirname(target))
        # Upload beside the page and rename, so a pulled cable cannot truncate it.
        temp = target + ".rm-design-tmp"
        with self.sftp.open(temp, "wb") as f:
            f.set_pipelined(True)
            f.write(data)
        try:
            self.sftp.chmod(temp, stat.S_IMODE(self.sftp.stat(target).st_mode or 0o644))
        except FileNotFoundError:
            pass
        self.sftp.posix_rename(temp, target)

    def restart_ui(self) -> None:
        self._systemctl("restart")

    @contextmanager
    def ui_stopped(self) -> Iterator[None]:
        """Pause the tablet UI, which otherwise saves its own copy over changed files.

        Newer firmware enters emergency mode after 4 failed starts in 10 minutes,
        so make all related changes in one go.
        """
        self._systemctl("stop")
        try:
            yield
        finally:
            self._systemctl("start")

    def _systemctl(self, action: str) -> None:
        _, stdout, stderr = self.client.exec_command(f"systemctl {action} xochitl", timeout=60)
        if stdout.channel.recv_exit_status() != 0:
            raise TabletError(f"Could not {action} the tablet UI: {stderr.read().decode().strip()}")


@contextmanager
def open_store() -> Iterator[Store]:
    """Connect using the RM_* environment variables."""
    if mock := os.environ.get("RM_MOCK_DIR"):
        yield LocalStore(Path(mock).expanduser())
        return

    host = os.environ.get("RM_SSH_HOST") or "10.11.99.1"
    key = os.environ.get("RM_SSH_KEY_PATH")
    if key and not Path(key).expanduser().is_file():
        raise TabletError(f"RM_SSH_KEY_PATH does not exist: {key}")
    client = paramiko.SSHClient()
    client.load_system_host_keys()
    # Accepts a host it has never seen, but still rejects one whose key changed.
    client.set_missing_host_key_policy(paramiko.AutoAddPolicy())
    try:
        client.connect(
            host,
            port=int(os.environ.get("RM_SSH_PORT") or 22),
            username=os.environ.get("RM_SSH_USER") or "root",
            password=os.environ.get("RM_SSH_PASSWORD") or None,
            key_filename=str(Path(key).expanduser()) if key else None,
            timeout=8,
            banner_timeout=8,
            auth_timeout=15,
        )
    except paramiko.BadHostKeyException as exc:
        client.close()
        raise TabletError(
            f"The SSH host key of {host} changed, which can happen after a tablet update. If you "
            f"expected that, run: ssh-keygen -R {host}"
        ) from exc
    except paramiko.AuthenticationException as exc:
        client.close()
        raise TabletError(
            f"{host} refused the login. Set RM_SSH_KEY_PATH, or RM_SSH_PASSWORD (on the tablet: "
            "Settings > Help > Copyrights and licenses)."
        ) from exc
    except (paramiko.SSHException, OSError, EOFError) as exc:
        client.close()
        raise TabletError(
            f"Could not reach the tablet at {host}: {exc}. Check that it is plugged in, awake and "
            "unlocked. Paper Pro and Paper Pure models also need developer mode for SSH."
        ) from exc
    try:
        yield SftpStore(client)
    finally:
        client.close()


# --------------------------------------------------------------------------
# Documents


def _read_json(store: Store, path: str) -> dict[str, Any] | None:
    data = store.read(path)
    if data is None:
        return None
    try:
        value = json.loads(data)
    except ValueError:
        return None
    return value if isinstance(value, dict) else None


def _page_ids(content: dict[str, Any]) -> list[str]:
    """Page UUIDs in order, for both the current and the older .content format."""
    if isinstance(c_pages := content.get("cPages"), dict):
        return [
            page["id"]
            for page in c_pages.get("pages") or []
            if not (page.get("deleted") or {}).get("value")
        ]
    return list(content.get("pages") or [])


def list_documents(store: Store, name_filter: str | None = None) -> list[dict[str, Any]]:
    out = []
    for name in store.names():
        uuid, ext = os.path.splitext(name)
        if ext != ".metadata":
            continue
        meta = _read_json(store, name)
        if not meta or meta.get("type") != "DocumentType":
            continue
        if meta.get("deleted") or meta.get("parent") == "trash":
            continue
        title = str(meta.get("visibleName", ""))
        if name_filter and name_filter.casefold() not in title.casefold():
            continue
        content = _read_json(store, f"{uuid}.content") or {}
        out.append(
            {
                "uuid": uuid,
                "name": title,
                "page_count": len(_page_ids(content)),
                "last_modified": meta.get("lastModified"),
            }
        )
    return sorted(out, key=lambda d: int(d["last_modified"] or 0), reverse=True)


def resolve_page(store: Store, notebook_uuid: str, page_index: int) -> tuple[str, str]:
    """Return (page_uuid, notebook name)."""
    if not _UUID.fullmatch(notebook_uuid):
        raise TabletError(f"Not a notebook UUID: {notebook_uuid!r}. Use list_notebooks to find one.")
    content = _read_json(store, f"{notebook_uuid}.content")
    if content is None:
        raise TabletError(f"No notebook {notebook_uuid} on the tablet. Use list_notebooks.")
    pages = _page_ids(content)
    if not 0 <= page_index < len(pages):
        raise TabletError(
            f"page_index {page_index} is out of range: the notebook has {len(pages)} page(s), "
            "counted from 0. Add pages on the tablet."
        )
    page_uuid = pages[page_index]
    if not _UUID.fullmatch(page_uuid):
        raise TabletError(f"Unexpected page id in the notebook: {page_uuid!r}")
    meta = _read_json(store, f"{notebook_uuid}.metadata") or {}
    return page_uuid, str(meta.get("visibleName", ""))


def _next_idx(idx: str) -> str:
    """A page sort key that comes straight after `idx`."""
    return idx[:-1] + chr(ord(idx[-1]) + 1) if idx and idx[-1] < "z" else idx + "b"


def append_pages(store: Store, notebook_uuid: str, pages: list[bytes]) -> list[tuple[int, str]]:
    """Add pages to the end of a notebook. Returns (page_index, page_uuid) for each.

    Call inside store.ui_stopped(): the page list is only read when the UI starts.
    """
    resolve_page(store, notebook_uuid, 0)  # validates the notebook
    content = _read_json(store, f"{notebook_uuid}.content") or {}
    meta = _read_json(store, f"{notebook_uuid}.metadata") or {}
    if content.get("fileType") != "notebook" or "pages" not in (content.get("cPages") or {}):
        raise TabletError("Pages can only be added to a notebook in the current file format.")
    listed = content["cPages"]["pages"]
    idx = max((p.get("idx", {}).get("value", "") for p in listed), default="") or "ba"
    clocks = [int(n) for n in re.findall(r'"timestamp": "\d+:(\d+)"', json.dumps(content))]
    stamp = f"1:{max(clocks, default=1) + 1}"
    now = str(int(time.time() * 1000))
    first = len(_page_ids(content))
    added = []
    for offset, data in enumerate(pages):
        page_uuid, idx = str(uuid.uuid4()), _next_idx(idx)
        # The page goes up before the list that mentions it, so a failure leaves no gap.
        store.write(page_path(notebook_uuid, page_uuid), data)
        listed.append(
            {
                "id": page_uuid,
                "idx": {"timestamp": stamp, "value": idx},
                "modifed": now,  # the tablet's own spelling
                "template": {"timestamp": stamp, "value": "Blank"},
            }
        )
        added.append((first + offset, page_uuid))
    content["pageCount"] = first + len(pages)
    meta["lastModified"] = now
    store.write(f"{notebook_uuid}.content", json.dumps(content, indent=4).encode())
    store.write(f"{notebook_uuid}.metadata", json.dumps(meta, indent=4).encode())
    return added


def page_path(notebook_uuid: str, page_uuid: str) -> str:
    return f"{notebook_uuid}/{page_uuid}.rm"
