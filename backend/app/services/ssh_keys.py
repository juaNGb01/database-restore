from __future__ import annotations

import base64
import hashlib
import io
import struct
from pathlib import Path

import paramiko
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric import ec, ed25519, rsa
from cryptography.hazmat.primitives.ciphers import Cipher, algorithms, modes


class SSHKeyLoadError(RuntimeError):
    """Erro ao carregar ou decodificar chave privada SSH (.ppk ou OpenSSH)."""


def _read_ssh_string(buf: bytes, offset: int) -> tuple[bytes, int]:
    if offset + 4 > len(buf):
        raise SSHKeyLoadError("Formato interno da chave PPK corrompido (tamanho).")
    length = struct.unpack(">I", buf[offset : offset + 4])[0]
    offset += 4
    if offset + length > len(buf):
        raise SSHKeyLoadError("Formato interno da chave PPK corrompido (dados).")
    return buf[offset : offset + length], offset + length


def _read_ssh_mpint(buf: bytes, offset: int) -> tuple[int, int]:
    raw, offset = _read_ssh_string(buf, offset)
    return int.from_bytes(raw, "big", signed=False), offset


def _decrypt_ppk_v2(enc_blob: bytes, encryption: str, passphrase: str) -> bytes:
    if encryption != "aes256-cbc":
        raise SSHKeyLoadError(f"Cifra PPK v2 nao suportada: {encryption}")
    pw = passphrase.encode("utf-8")
    k1 = hashlib.sha1(b"\x00\x00\x00\x00" + pw).digest()
    k2 = hashlib.sha1(b"\x00\x00\x00\x01" + pw).digest()
    key = (k1 + k2)[:32]
    iv = b"\x00" * 16
    decryptor = Cipher(algorithms.AES(key), modes.CBC(iv)).decryptor()
    return decryptor.update(enc_blob) + decryptor.finalize()


def _decrypt_ppk_v3(
    enc_blob: bytes,
    encryption: str,
    headers: dict[str, str],
    passphrase: str,
) -> bytes:
    if encryption != "aes256-cbc":
        raise SSHKeyLoadError(f"Cifra PPK v3 nao suportada: {encryption}")
    try:
        from argon2.low_level import Type, hash_secret_raw
    except ImportError as exc:
        raise SSHKeyLoadError(
            "Biblioteca 'argon2-cffi' necessaria para chaves .ppk v3 com passphrase."
        ) from exc

    kdf_name = headers.get("Key-Derivation", "").strip().lower()
    argon_types = {
        "argon2id": Type.ID,
        "argon2i": Type.I,
        "argon2d": Type.D,
    }
    if kdf_name not in argon_types:
        raise SSHKeyLoadError(f"KDF PPK v3 nao suportado: {kdf_name}")

    memory_kb = int(headers.get("Argon2-Memory", "8192"))
    passes = int(headers.get("Argon2-Passes", "13"))
    parallelism = int(headers.get("Argon2-Parallelism", "1"))
    salt = bytes.fromhex(headers.get("Argon2-Salt", ""))

    derived = hash_secret_raw(
        secret=passphrase.encode("utf-8"),
        salt=salt,
        time_cost=passes,
        memory_cost=memory_kb,
        parallelism=parallelism,
        hash_len=80,
        type=argon_types[kdf_name],
    )
    key = derived[:32]
    iv = derived[32:48]
    decryptor = Cipher(algorithms.AES(key), modes.CBC(iv)).decryptor()
    return decryptor.update(enc_blob) + decryptor.finalize()


def _ppk_blobs_to_openssh_pem(key_type: str, pub_blob: bytes, priv_blob: bytes) -> bytes:
    """Converte blobs public/private de PPK para chave privada OpenSSH PEM em memoria."""
    if key_type == "ssh-rsa":
        _, off = _read_ssh_string(pub_blob, 0)
        e, off = _read_ssh_mpint(pub_blob, off)
        n, _ = _read_ssh_mpint(pub_blob, off)

        d, off = _read_ssh_mpint(priv_blob, 0)
        p, off = _read_ssh_mpint(priv_blob, off)
        q, off = _read_ssh_mpint(priv_blob, off)
        iqmp, _ = _read_ssh_mpint(priv_blob, off)

        dmp1 = rsa.rsa_crt_dmp1(d, p)
        dmq1 = rsa.rsa_crt_dmq1(d, q)
        pub_nums = rsa.RSAPublicNumbers(e=e, n=n)
        priv_nums = rsa.RSAPrivateNumbers(
            p=p, q=q, d=d, dmp1=dmp1, dmq1=dmq1, iqmp=iqmp, public_numbers=pub_nums
        )
        private_key = priv_nums.private_key()
        return private_key.private_bytes(
            encoding=serialization.Encoding.PEM,
            format=serialization.PrivateFormat.OpenSSH,
            encryption_algorithm=serialization.NoEncryption(),
        )

    if key_type == "ssh-ed25519":
        raw_priv, _ = _read_ssh_string(priv_blob, 0)
        private_key = ed25519.Ed25519PrivateKey.from_private_bytes(raw_priv)
        return private_key.private_bytes(
            encoding=serialization.Encoding.PEM,
            format=serialization.PrivateFormat.OpenSSH,
            encryption_algorithm=serialization.NoEncryption(),
        )

    ecdsa_curves = {
        "ecdsa-sha2-nistp256": ec.SECP256R1(),
        "ecdsa-sha2-nistp384": ec.SECP384R1(),
        "ecdsa-sha2-nistp521": ec.SECP521R1(),
    }
    if key_type in ecdsa_curves:
        priv_val, _ = _read_ssh_mpint(priv_blob, 0)
        private_key = ec.derive_private_key(priv_val, ecdsa_curves[key_type])
        return private_key.private_bytes(
            encoding=serialization.Encoding.PEM,
            format=serialization.PrivateFormat.OpenSSH,
            encryption_algorithm=serialization.NoEncryption(),
        )

    raise SSHKeyLoadError(f"Tipo de chave PPK nao suportado: {key_type}")


def _load_ppk_key(raw_text: str, passphrase: str | None) -> paramiko.PKey:
    lines = [line.rstrip("\r\n") for line in raw_text.splitlines()]
    if not lines or not lines[0].startswith("PuTTY-User-Key-File-"):
        raise SSHKeyLoadError("Cabecalho PuTTY (.ppk) invalido.")

    header_first = lines[0]
    if header_first.startswith("PuTTY-User-Key-File-2:"):
        version = 2
    elif header_first.startswith("PuTTY-User-Key-File-3:"):
        version = 3
    else:
        raise SSHKeyLoadError(f"Versao PPK nao suportada: {header_first}")

    key_type = header_first.split(":", 1)[1].strip()
    headers: dict[str, str] = {}
    idx = 1
    pub_lines: list[str] = []
    priv_lines: list[str] = []

    while idx < len(lines):
        line = lines[idx]
        idx += 1
        if ":" not in line:
            continue
        k, v = line.split(":", 1)
        k = k.strip()
        v = v.strip()
        if k == "Public-Lines":
            count = int(v)
            pub_lines = lines[idx : idx + count]
            idx += count
        elif k == "Private-Lines":
            count = int(v)
            priv_lines = lines[idx : idx + count]
            idx += count
        else:
            headers[k] = v

    pub_blob = base64.b64decode("".join(pub_lines))
    priv_blob = base64.b64decode("".join(priv_lines))
    encryption = headers.get("Encryption", "none").strip().lower()

    if encryption != "none":
        if not passphrase:
            raise SSHKeyLoadError("Esta chave .ppk exige passphrase.")
        if version == 2:
            priv_blob = _decrypt_ppk_v2(priv_blob, encryption, passphrase)
        else:
            priv_blob = _decrypt_ppk_v3(priv_blob, encryption, headers, passphrase)

    try:
        openssh_pem = _ppk_blobs_to_openssh_pem(key_type, pub_blob, priv_blob)
    except Exception as exc:
        if encryption != "none":
            raise SSHKeyLoadError(
                "Falha ao descriptografar a chave .ppk. Verifique a passphrase informada."
            ) from exc
        raise SSHKeyLoadError(f"Falha ao converter chave .ppk: {exc}") from exc

    return _load_openssh_pem(openssh_pem.decode("utf-8"), passphrase=None)


def _load_openssh_pem(raw_text: str, passphrase: str | None) -> paramiko.PKey:
    key_classes = (
        paramiko.Ed25519Key,
        paramiko.RSAKey,
        paramiko.ECDSAKey,
    )
    last_error: Exception | None = None
    for cls in key_classes:
        try:
            return cls.from_private_key(io.StringIO(raw_text), password=passphrase)
        except paramiko.PasswordRequiredException as exc:
            raise SSHKeyLoadError("Esta chave privada exige passphrase.") from exc
        except Exception as exc:
            last_error = exc
    raise SSHKeyLoadError(
        f"Nao foi possivel carregar a chave privada SSH (verifique formato e passphrase): {last_error}"
    )


def load_ssh_private_key(key_path: str | Path, passphrase: str | None = None) -> paramiko.PKey:
    """Carrega chave privada OpenSSH ou PuTTY (.ppk v2/v3) diretamente em memoria."""
    path = Path(key_path).expanduser()
    if not path.is_file():
        raise SSHKeyLoadError(f"Arquivo de chave privada nao encontrado: {path}")

    try:
        raw_text = path.read_text(encoding="utf-8", errors="strict")
    except Exception as exc:
        raise SSHKeyLoadError(f"Nao foi possivel ler o arquivo de chave '{path}': {exc}") from exc

    if raw_text.lstrip().startswith("PuTTY-User-Key-File-"):
        return _load_ppk_key(raw_text, passphrase)
    return _load_openssh_pem(raw_text, passphrase)
