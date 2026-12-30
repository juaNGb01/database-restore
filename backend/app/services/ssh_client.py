from __future__ import annotations

import os
import posixpath
import re
import shlex
import socket
import threading
import time
from dataclasses import dataclass
from typing import BinaryIO, Callable

import paramiko

from app.config import Settings
from app.database import get_connection, utc_now_iso
from app.schemas import (
    ConnectionConfigPublic,
    ConnectionConfigUpdate,
    ConnectionTestResponse,
    DbCheckResponse,
    DiskUsageInfo,
    SystemDiskResponse,
)
from app.services.ssh_keys import SSHKeyLoadError, load_ssh_private_key

GIB = 1024**3
DEFAULT_PROTECTED_DBS: frozenset[str] = frozenset(
    {"SAMPLE", "TOOLSDB", "ADMIN", "SYSIBM", "PROD"}
)
DB_CHECK_LINE_RE = re.compile(
    r"DB_CHECK\s+db=(\S+)\s+protected=([01])\s+dir_exists=([01])\s+catalog_exists=([01])"
)


def build_db_check_response(
    *,
    db_name: str,
    databases_dir: str,
    protected: bool,
    dir_exists: bool,
    catalog_exists: bool,
    catalog_checked: bool,
) -> DbCheckResponse:
    exists = dir_exists or catalog_exists
    target_dir = posixpath.join(databases_dir, db_name)
    if protected:
        msg = f"O banco '{db_name}' esta na lista de bancos protegidos e nao pode ser sobrescrito."
    elif dir_exists and catalog_exists:
        msg = f"Pasta {target_dir} e banco '{db_name}' no catalogo DB2 ja existem."
    elif dir_exists:
        msg = f"Pasta {target_dir} ja existe no servidor."
    elif catalog_exists:
        msg = f"Banco '{db_name}' ja existe no catalogo DB2."
    else:
        msg = f"Banco '{db_name}' disponivel para restauracao."
    return DbCheckResponse(
        db_name=db_name,
        protected=protected,
        dir_exists=dir_exists,
        catalog_exists=catalog_exists,
        catalog_checked=catalog_checked,
        exists=exists,
        message=msg,
    )


@dataclass
class ConnectionProfile:
    host: str
    port: int
    username: str
    key_path: str
    passphrase: str | None = None


class ConnectionStore:
    """Armazena perfil SSH no SQLite local e mantem a passphrase apenas em memoria."""

    def __init__(self, settings: Settings) -> None:
        self._settings = settings
        self._lock = threading.Lock()
        self._passphrase: str | None = None

    def get_profile(self) -> ConnectionProfile:
        with get_connection(self._settings.db_path) as conn:
            row = conn.execute(
                "SELECT host, port, username, key_path FROM connection_config WHERE id = 1"
            ).fetchone()

        with self._lock:
            passphrase = self._passphrase

        if row is None:
            return ConnectionProfile(
                host=self._settings.ssh_host,
                port=self._settings.ssh_port,
                username=self._settings.ssh_user,
                key_path=self._settings.ssh_key_path,
                passphrase=passphrase,
            )

        return ConnectionProfile(
            host=row["host"],
            port=int(row["port"]),
            username=row["username"],
            key_path=row["key_path"],
            passphrase=passphrase,
        )

    def get_public(self) -> ConnectionConfigPublic:
        p = self.get_profile()
        return ConnectionConfigPublic(
            host=p.host,
            port=p.port,
            username=p.username,
            key_path=p.key_path,
            has_passphrase_in_memory=bool(p.passphrase),
        )

    def update_profile(self, data: ConnectionConfigUpdate) -> ConnectionConfigPublic:
        with get_connection(self._settings.db_path) as conn:
            conn.execute(
                """
                INSERT INTO connection_config (id, host, port, username, key_path, updated_at)
                VALUES (1, ?, ?, ?, ?, ?)
                ON CONFLICT(id) DO UPDATE SET
                    host = excluded.host,
                    port = excluded.port,
                    username = excluded.username,
                    key_path = excluded.key_path,
                    updated_at = excluded.updated_at
                """,
                (
                    data.host.strip(),
                    data.port,
                    data.username.strip(),
                    data.key_path.strip(),
                    utc_now_iso(),
                ),
            )

        with self._lock:
            if data.passphrase is not None:
                self._passphrase = data.passphrase or None

        return self.get_public()


class SSHOperationError(RuntimeError):
    """Erro em operacao remota via SSH/SFTP."""


class BaseUploadSession:
    """Sessao de escrita em streaming para um arquivo .001 no destino."""

    def write(self, chunk: bytes) -> None:
        raise NotImplementedError

    def finish(self) -> None:
        raise NotImplementedError

    def abort(self) -> None:
        raise NotImplementedError


class BaseSSHBackend:
    def test_connection(self, profile: ConnectionProfile) -> ConnectionTestResponse:
        raise NotImplementedError

    def get_disk_usage(self, profile: ConnectionProfile) -> SystemDiskResponse:
        raise NotImplementedError

    def get_protected_dbs(self, profile: ConnectionProfile) -> set[str]:
        raise NotImplementedError

    def check_db_exists(self, profile: ConnectionProfile, db_name: str) -> DbCheckResponse:
        raise NotImplementedError

    def open_upload_session(
        self,
        profile: ConnectionProfile,
        remote_final_path: str,
    ) -> BaseUploadSession:
        raise NotImplementedError

    def upload_backup(
        self,
        profile: ConnectionProfile,
        stream: BinaryIO,
        remote_final_path: str,
        on_progress: Callable[[int], None],
        cancel_event: threading.Event,
    ) -> int:
        raise NotImplementedError

    def run_restore(
        self,
        profile: ConnectionProfile,
        db_name: str,
        remote_backup_path: str,
        keep_backup: bool,
        on_line: Callable[[str], None],
        cancel_event: threading.Event,
    ) -> int:
        raise NotImplementedError


SFTP_WINDOW_SIZE = 32 * 1024 * 1024  # 32 MiB (padrao do paramiko e apenas 2 MiB)
SFTP_MAX_PACKET_SIZE = 65536         # 64 KiB


class ParamikoUploadSession(BaseUploadSession):
    """Streaming SFTP com janela SSH de 32 MiB e pipelining, sem copia local em disco."""

    def __init__(
        self,
        client: paramiko.SSHClient,
        sftp: paramiko.SFTPClient,
        remote_final_path: str,
        uploads_dir: str,
    ) -> None:
        self._client = client
        self._sftp = sftp
        self._remote_final_path = remote_final_path
        self._part_path = f"{remote_final_path}.filepart"
        self._closed = False

        parent_dir = posixpath.dirname(remote_final_path)
        if parent_dir and parent_dir != uploads_dir:
            try:
                self._sftp.stat(parent_dir)
            except OSError:
                self._sftp.mkdir(parent_dir)

        self._fh = self._sftp.open(self._part_path, "wb", bufsize=256 * 1024)
        self._fh.set_pipelined(True)

    def write(self, chunk: bytes) -> None:
        if chunk:
            self._fh.write(chunk)

    def finish(self) -> None:
        if self._closed:
            return
        self._closed = True
        try:
            self._fh.close()
            try:
                self._sftp.chmod(self._part_path, 0o660)
            except OSError:
                pass
            self._sftp.posix_rename(self._part_path, self._remote_final_path)
            try:
                self._sftp.chmod(self._remote_final_path, 0o660)
            except OSError:
                pass
        finally:
            self._sftp.close()
            self._client.close()

    def abort(self) -> None:
        if self._closed:
            return
        self._closed = True
        try:
            try:
                self._fh.close()
            except Exception:
                pass
            try:
                self._sftp.remove(self._part_path)
            except OSError:
                pass
        finally:
            self._sftp.close()
            self._client.close()


class ParamikoSSHBackend(BaseSSHBackend):
    def __init__(self, settings: Settings) -> None:
        self._settings = settings

    @staticmethod
    def _create_tuned_socket(host: str, port: int, timeout: float = 15.0) -> socket.socket:
        """Abre socket TCP com buffers de 4 MiB e TCP_NODELAY para evitar gargalo em VPN/alta latencia."""
        sock = socket.create_connection((host, port), timeout=timeout)
        try:
            sock.setsockopt(socket.SOL_SOCKET, socket.SO_SNDBUF, 4 * 1024 * 1024)
            sock.setsockopt(socket.SOL_SOCKET, socket.SO_RCVBUF, 4 * 1024 * 1024)
            sock.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
        except OSError:
            pass
        return sock

    def _connect(self, profile: ConnectionProfile) -> paramiko.SSHClient:
        if not profile.host:
            raise SSHOperationError("Host SSH nao configurado.")
        if not profile.key_path:
            raise SSHOperationError(
                "Caminho da chave privada (.ppk ou OpenSSH) nao configurado."
            )

        try:
            pkey = load_ssh_private_key(profile.key_path, profile.passphrase)
        except SSHKeyLoadError as exc:
            raise SSHOperationError(str(exc)) from exc

        sock: socket.socket | None = None
        client = paramiko.SSHClient()
        client.set_missing_host_key_policy(paramiko.AutoAddPolicy())
        try:
            sock = self._create_tuned_socket(profile.host, profile.port, timeout=15.0)
            client.connect(
                hostname=profile.host,
                port=profile.port,
                username=profile.username,
                pkey=pkey,
                sock=sock,
                timeout=15.0,
                banner_timeout=15.0,
                auth_timeout=15.0,
                look_for_keys=False,
                allow_agent=False,
            )
        except Exception as exc:
            if sock is not None:
                try:
                    sock.close()
                except OSError:
                    pass
            raise SSHOperationError(
                f"Falha ao conectar via SSH em {profile.username}@{profile.host}:{profile.port}: {exc}"
            ) from exc
        return client

    def open_upload_session(
        self,
        profile: ConnectionProfile,
        remote_final_path: str,
    ) -> BaseUploadSession:
        client = self._connect(profile)
        try:
            sftp = client.open_sftp()
            return ParamikoUploadSession(
                client=client,
                sftp=sftp,
                remote_final_path=remote_final_path,
                uploads_dir=self._settings.uploads_dir,
            )
        except Exception as exc:
            client.close()
            raise SSHOperationError(f"Falha ao abrir sessao SFTP: {exc}") from exc

    @staticmethod
    def _exec_simple(client: paramiko.SSHClient, cmd: str, timeout: float = 20.0) -> tuple[int, str, str]:
        _, stdout, stderr = client.exec_command(cmd, timeout=timeout)
        exit_status = stdout.channel.recv_exit_status()
        out = stdout.read().decode("utf-8", errors="replace")
        err = stderr.read().decode("utf-8", errors="replace")
        return exit_status, out, err

    def _read_remote_df(self, client: paramiko.SSHClient, target_path: str) -> DiskUsageInfo:
        quoted = shlex.quote(target_path)
        rc, out, _ = self._exec_simple(client, f"df -PB1 {quoted} | tail -n 1")
        if rc != 0 or not out.strip():
            return DiskUsageInfo(
                path=target_path,
                exists=False,
                total_bytes=0,
                used_bytes=0,
                free_bytes=0,
                free_gb=0.0,
                used_percent=0.0,
            )
        parts = out.strip().split()
        if len(parts) < 5:
            return DiskUsageInfo(
                path=target_path,
                exists=False,
                total_bytes=0,
                used_bytes=0,
                free_bytes=0,
                free_gb=0.0,
                used_percent=0.0,
            )
        total = int(parts[1])
        used = int(parts[2])
        avail = int(parts[3])
        used_pct = round((used / total) * 100.0, 2) if total > 0 else 0.0
        return DiskUsageInfo(
            path=target_path,
            exists=True,
            total_bytes=total,
            used_bytes=used,
            free_bytes=avail,
            free_gb=round(avail / GIB, 2),
            used_percent=used_pct,
        )

    def test_connection(self, profile: ConnectionProfile) -> ConnectionTestResponse:
        client = self._connect(profile)
        try:
            _, host_out, _ = self._exec_simple(client, "hostname")
            hostname = host_out.strip() or profile.host

            uploads_q = shlex.quote(self._settings.uploads_dir)
            rc_up, _, _ = self._exec_simple(client, f"test -d {uploads_q} && test -w {uploads_q}")
            uploads_writable = rc_up == 0

            sudo_cmd = (
                f"sudo -n -u {shlex.quote(self._settings.db2_user)} "
                f"{shlex.quote(self._settings.script_path)} --help"
            )
            rc_sudo, _, err_sudo = self._exec_simple(client, sudo_cmd)
            sudo_ok = rc_sudo == 0

            disk = SystemDiskResponse(
                uploads=self._read_remote_df(client, self._settings.uploads_dir),
                databases=self._read_remote_df(client, self._settings.databases_dir),
                min_free_disk_gb=self._settings.min_free_disk_gb,
                restore_disk_multiplier=self._settings.restore_disk_multiplier,
            )

            issues: list[str] = []
            if not uploads_writable:
                issues.append(f"Sem permissao de escrita em {self._settings.uploads_dir}.")
            if not sudo_ok:
                issues.append(
                    f"Sudo sem senha para {self._settings.db2_user} nao autorizado ({err_sudo.strip() or 'verifique /etc/sudoers.d/restore_db2'})."
                )

            ok = uploads_writable and sudo_ok
            msg = (
                f"Conexao validada em {hostname}. Pronto para upload e restore."
                if ok
                else " ".join(issues)
            )
            return ConnectionTestResponse(
                ok=ok,
                message=msg,
                mock_mode=False,
                server_hostname=hostname,
                sudo_ok=sudo_ok,
                uploads_writable=uploads_writable,
                disk=disk,
            )
        finally:
            client.close()

    def get_disk_usage(self, profile: ConnectionProfile) -> SystemDiskResponse:
        client = self._connect(profile)
        try:
            return SystemDiskResponse(
                uploads=self._read_remote_df(client, self._settings.uploads_dir),
                databases=self._read_remote_df(client, self._settings.databases_dir),
                min_free_disk_gb=self._settings.min_free_disk_gb,
                restore_disk_multiplier=self._settings.restore_disk_multiplier,
            )
        finally:
            client.close()

    def get_protected_dbs(self, profile: ConnectionProfile) -> set[str]:
        protected = set(DEFAULT_PROTECTED_DBS)
        try:
            client = self._connect(profile)
        except SSHOperationError:
            return protected
        try:
            conf_q = shlex.quote(self._settings.protected_dbs_file)
            rc, out, _ = self._exec_simple(client, f"cat {conf_q} 2>/dev/null")
            if rc == 0 and out:
                for raw_line in out.splitlines():
                    cleaned = raw_line.split("#", 1)[0].strip().upper()
                    if cleaned:
                        protected.add(cleaned)
        finally:
            client.close()
        return protected

    def check_db_exists(self, profile: ConnectionProfile, db_name: str) -> DbCheckResponse:
        normalized = db_name.strip().upper()
        client = self._connect(profile)
        try:
            # 1) Tenta a validacao completa do proprio script_restore.sh (--check-db):
            # verifica pasta + catalogo DB2 (db2 list db directory) + protected_dbs.conf como db2inst1
            check_cmd = (
                f"sudo -n -u {shlex.quote(self._settings.db2_user)} "
                f"{shlex.quote(self._settings.script_path)} --check-db {shlex.quote(normalized)}"
            )
            rc, out, _ = self._exec_simple(client, check_cmd)
            if rc == 0:
                match = DB_CHECK_LINE_RE.search(out)
                if match:
                    return build_db_check_response(
                        db_name=normalized,
                        databases_dir=self._settings.databases_dir,
                        protected=match.group(2) == "1",
                        dir_exists=match.group(3) == "1",
                        catalog_exists=match.group(4) == "1",
                        catalog_checked=True,
                    )

            # 2) Fallback automatico caso o script no servidor ainda nao tenha --check-db:
            # checa pasta em /db2/DATABASES01/<DB> e lista de protegidos diretamente
            target_dir = posixpath.join(self._settings.databases_dir, normalized)
            rc_dir, _, _ = self._exec_simple(client, f"test -d {shlex.quote(target_dir)}")
            dir_exists = rc_dir == 0

            protected_set = set(DEFAULT_PROTECTED_DBS)
            conf_q = shlex.quote(self._settings.protected_dbs_file)
            rc_conf, out_conf, _ = self._exec_simple(client, f"cat {conf_q} 2>/dev/null")
            if rc_conf == 0 and out_conf:
                for raw_line in out_conf.splitlines():
                    cleaned = raw_line.split("#", 1)[0].strip().upper()
                    if cleaned:
                        protected_set.add(cleaned)

            return build_db_check_response(
                db_name=normalized,
                databases_dir=self._settings.databases_dir,
                protected=normalized in protected_set,
                dir_exists=dir_exists,
                catalog_exists=False,
                catalog_checked=False,
            )
        finally:
            client.close()

    def upload_backup(
        self,
        profile: ConnectionProfile,
        stream: BinaryIO,
        remote_final_path: str,
        on_progress: Callable[[int], None],
        cancel_event: threading.Event,
    ) -> int:
        session = self.open_upload_session(profile, remote_final_path)
        total_sent = 0
        try:
            while True:
                if cancel_event.is_set():
                    raise SSHOperationError("Upload cancelado pelo usuario.")
                chunk = stream.read(1024 * 1024)
                if not chunk:
                    break
                session.write(chunk)
                total_sent += len(chunk)
                on_progress(total_sent)
            session.finish()
            return total_sent
        except Exception:
            session.abort()
            raise

    def run_restore(
        self,
        profile: ConnectionProfile,
        db_name: str,
        remote_backup_path: str,
        keep_backup: bool,
        on_line: Callable[[str], None],
        cancel_event: threading.Event,
    ) -> int:
        client = self._connect(profile)
        try:
            args = [
                "sudo",
                "-n",
                "-u",
                self._settings.db2_user,
                self._settings.script_path,
                "--db",
                db_name,
                "--backup",
                remote_backup_path,
                "--yes",
            ]
            if keep_backup:
                args.append("--keep-backup")

            cmd = " ".join(shlex.quote(a) for a in args)
            transport = client.get_transport()
            if transport is None:
                raise SSHOperationError("Transporte SSH indisponivel.")

            channel = transport.open_session()
            # Aloca PTY para que Ctrl+C (\x03 / SIGINT) e o fechamento (SIGHUP)
            # sejam propagados pelo sudo ao script_restore.sh e processos filhos DB2.
            channel.get_pty(term="dumb", width=200, height=50)
            channel.set_combine_stderr(True)
            channel.exec_command(cmd)

            buffer = ""
            cancel_sent_at: float | None = None
            while True:
                if cancel_event.is_set() and cancel_sent_at is None:
                    cancel_sent_at = time.monotonic()
                    on_line("[UI] Cancelamento solicitado — enviando SIGINT (Ctrl+C) ao processo remoto...")
                    try:
                        channel.send("\x03")
                    except Exception:
                        channel.close()
                        return 130

                if channel.recv_ready():
                    data = channel.recv(4096).decode("utf-8", errors="replace")
                    if data:
                        buffer += data
                        while "\n" in buffer:
                            line, buffer = buffer.split("\n", 1)
                            on_line(line.rstrip("\r"))
                elif channel.exit_status_ready():
                    while channel.recv_ready():
                        data = channel.recv(4096).decode("utf-8", errors="replace")
                        if not data:
                            break
                        buffer += data
                    if buffer:
                        for rem in buffer.splitlines():
                            on_line(rem.rstrip("\r"))
                    return channel.recv_exit_status()
                else:
                    if cancel_sent_at is not None and (time.monotonic() - cancel_sent_at) >= 5.0:
                        on_line("[UI] Processo remoto nao encerrou em 5s — encerrando canal SSH (SIGHUP)...")
                        try:
                            channel.send("\x03")
                        except Exception:
                            pass
                        channel.close()
                        return 130
                    time.sleep(0.1)
        finally:
            client.close()


class MockUploadSession(BaseUploadSession):
    def __init__(self) -> None:
        self.bytes_written = 0

    def write(self, chunk: bytes) -> None:
        self.bytes_written += len(chunk)
        if os.environ.get("RESTORE_API_ENV") != "test":
            time.sleep(0.01)

    def finish(self) -> None:
        pass

    def abort(self) -> None:
        pass


class MockSSHBackend(BaseSSHBackend):
    """Backend simulado para testar o fluxo completo localmente sem servidor DB2."""

    def __init__(self, settings: Settings) -> None:
        self._settings = settings

    def open_upload_session(
        self,
        profile: ConnectionProfile,
        remote_final_path: str,
    ) -> BaseUploadSession:
        return MockUploadSession()

    def _mock_disk(self) -> SystemDiskResponse:
        uploads = DiskUsageInfo(
            path=self._settings.uploads_dir,
            exists=True,
            total_bytes=200 * GIB,
            used_bytes=45 * GIB,
            free_bytes=155 * GIB,
            free_gb=155.0,
            used_percent=22.5,
        )
        databases = DiskUsageInfo(
            path=self._settings.databases_dir,
            exists=True,
            total_bytes=500 * GIB,
            used_bytes=180 * GIB,
            free_bytes=320 * GIB,
            free_gb=320.0,
            used_percent=36.0,
        )
        return SystemDiskResponse(
            uploads=uploads,
            databases=databases,
            min_free_disk_gb=self._settings.min_free_disk_gb,
            restore_disk_multiplier=self._settings.restore_disk_multiplier,
        )

    def test_connection(self, profile: ConnectionProfile) -> ConnectionTestResponse:
        return ConnectionTestResponse(
            ok=True,
            message=f"[MODO SIMULADO] Conexao OK com {profile.host or 'mock-ubuntu'}.",
            mock_mode=True,
            server_hostname=profile.host or "srv-mock-db2",
            sudo_ok=True,
            uploads_writable=True,
            disk=self._mock_disk(),
        )

    def get_disk_usage(self, profile: ConnectionProfile) -> SystemDiskResponse:
        return self._mock_disk()

    def get_protected_dbs(self, profile: ConnectionProfile) -> set[str]:
        return set(DEFAULT_PROTECTED_DBS)

    def check_db_exists(self, profile: ConnectionProfile, db_name: str) -> DbCheckResponse:
        normalized = db_name.strip().upper()
        is_prot = normalized in DEFAULT_PROTECTED_DBS
        # Em modo simulado, 'TESTEX' simula um banco ja existente (pasta + catalogo) para testes
        simulated_existing = normalized == "TESTEX"
        return build_db_check_response(
            db_name=normalized,
            databases_dir=self._settings.databases_dir,
            protected=is_prot,
            dir_exists=simulated_existing,
            catalog_exists=simulated_existing,
            catalog_checked=True,
        )

    def upload_backup(
        self,
        profile: ConnectionProfile,
        stream: BinaryIO,
        remote_final_path: str,
        on_progress: Callable[[int], None],
        cancel_event: threading.Event,
    ) -> int:
        total = 0
        while True:
            if cancel_event.is_set():
                raise SSHOperationError("Upload cancelado pelo usuario.")
            chunk = stream.read(256 * 1024)
            if not chunk:
                break
            total += len(chunk)
            on_progress(total)
            if os.environ.get("RESTORE_API_ENV") != "test":
                time.sleep(0.05)
        return total

    def run_restore(
        self,
        profile: ConnectionProfile,
        db_name: str,
        remote_backup_path: str,
        keep_backup: bool,
        on_line: Callable[[str], None],
        cancel_event: threading.Event,
    ) -> int:
        delay = 0.01 if os.environ.get("RESTORE_API_ENV") == "test" else 0.45
        steps = [
            f"Log da execucao: /db2/scripts/logs/restore_{db_name}_mock.log",
            f"Backup origem: MOCK ({remote_backup_path})",
            "db2ckbkp -h: verificacao da imagem concluida com sucesso",
            "BACKUP MODE: ONLINE",
            "Gerando redirect....",
            "Ajustando redirect.clt automaticamente...",
            f"+ Executando db2 -stvf /db2/DATABASES01/{db_name}/redirect.clt ...",
            "Restauracao via redirect concluida com sucesso (RC=0).",
            f">> Rollforward do banco de dados {db_name} (backup ONLINE)",
            ">> Reduzir todo o banco no minimo",
            (
                f"Backup mantido na area de staging (--keep-backup ativo): {remote_backup_path}"
                if keep_backup
                else f"Backup removido do staging: {remote_backup_path}"
            ),
        ]
        for line in steps:
            if cancel_event.is_set():
                on_line("[MOCK] Execucao cancelada pelo usuario.")
                return 130
            on_line(line)
            time.sleep(delay)
        return 0
