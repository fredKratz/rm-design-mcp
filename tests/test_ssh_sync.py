"""Exercise the SFTP path against an in-process SSH server."""

import os
import socket
import threading

import paramiko
import pytest

from rm_design_mcp import ssh_sync


class Auth(paramiko.ServerInterface):
    def check_auth_password(self, username, password):
        ok = (username, password) == ("root", "test-only")
        return paramiko.AUTH_SUCCESSFUL if ok else paramiko.AUTH_FAILED

    def check_channel_request(self, kind, chanid):
        return paramiko.OPEN_SUCCEEDED


class Files(paramiko.SFTPServerInterface):
    """Serves real paths; the store root is a temporary folder."""

    def list_folder(self, path):
        return [paramiko.SFTPAttributes.from_stat(e.stat(), e.name) for e in os.scandir(path)]

    def stat(self, path):
        try:
            return paramiko.SFTPAttributes.from_stat(os.stat(path))
        except OSError as exc:
            return paramiko.SFTPServer.convert_errno(exc.errno)

    lstat = stat

    def chattr(self, path, attr):
        os.chmod(path, attr.st_mode)
        return paramiko.SFTP_OK

    def mkdir(self, path, attr):
        os.mkdir(path)
        return paramiko.SFTP_OK

    def posix_rename(self, old, new):
        os.replace(old, new)
        return paramiko.SFTP_OK

    def open(self, path, flags, attr):
        try:
            f = os.fdopen(os.open(path, flags, 0o600), "wb" if flags & os.O_WRONLY else "rb")
        except OSError as exc:
            return paramiko.SFTPServer.convert_errno(exc.errno)
        handle = paramiko.SFTPHandle(flags)
        handle.readfile = handle.writefile = f
        handle.stat = lambda: paramiko.SFTPAttributes.from_stat(os.fstat(f.fileno()))
        return handle


@pytest.fixture
def server(tmp_path, monkeypatch):
    listener = socket.create_server(("127.0.0.1", 0))
    transports = []

    def serve():
        try:
            conn, _ = listener.accept()
        except OSError:
            return
        transport = paramiko.Transport(conn)
        transport.add_server_key(paramiko.RSAKey.generate(2048))
        transport.set_subsystem_handler("sftp", paramiko.SFTPServer, Files)
        transports.append(transport)
        try:
            transport.start_server(server=Auth())
        except (paramiko.SSHException, EOFError):
            pass

    threading.Thread(target=serve, daemon=True).start()
    monkeypatch.delenv("RM_MOCK_DIR", raising=False)
    monkeypatch.delenv("RM_SSH_KEY_PATH", raising=False)
    monkeypatch.setenv("RM_SSH_HOST", "127.0.0.1")
    monkeypatch.setenv("RM_SSH_PORT", str(listener.getsockname()[1]))
    monkeypatch.setenv("RM_SSH_PASSWORD", "test-only")
    yield
    listener.close()
    for transport in transports:
        transport.close()


def test_sftp_round_trip(server, tmp_path):
    with ssh_sync.open_store() as store:
        store.root = str(tmp_path)
        assert store.read("nb/page.rm") is None
        payload = os.urandom(200_000)
        store.write("nb/page.rm", b"old")
        os.chmod(tmp_path / "nb" / "page.rm", 0o644)
        store.write("nb/page.rm", payload)
        assert store.read("nb/page.rm") == payload
        assert store.names() == ["nb"]
    assert [p.name for p in (tmp_path / "nb").iterdir()] == ["page.rm"]
    assert (tmp_path / "nb" / "page.rm").stat().st_mode & 0o777 == 0o644


def test_wrong_password_is_explained(server, monkeypatch):
    monkeypatch.setenv("RM_SSH_PASSWORD", "nope")
    with pytest.raises(ssh_sync.TabletError, match="refused the login"):
        with ssh_sync.open_store():
            pass


def test_unreachable_tablet_is_explained(monkeypatch):
    with socket.create_server(("127.0.0.1", 0)) as s:
        port = s.getsockname()[1]
    monkeypatch.delenv("RM_MOCK_DIR", raising=False)
    monkeypatch.delenv("RM_SSH_KEY_PATH", raising=False)
    monkeypatch.setenv("RM_SSH_HOST", "127.0.0.1")
    monkeypatch.setenv("RM_SSH_PORT", str(port))
    with pytest.raises(ssh_sync.TabletError, match="Could not reach"):
        with ssh_sync.open_store():
            pass
