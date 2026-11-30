"""Firma Ed25519 entre bancos (doc 02, sección 1). Sin dependencias de base de datos."""

import base64
import hashlib
import json
from functools import lru_cache
from pathlib import Path

from cryptography.exceptions import InvalidSignature
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey, Ed25519PublicKey
from cryptography.hazmat.primitives.serialization import (
    Encoding,
    PublicFormat,
    load_pem_private_key,
    load_pem_public_key,
)


def cadena_canonica(
    metodo: str, ruta: str, banco_id: str, idempotency_key: str, timestamp: str, cuerpo: str
) -> str:
    """METODO / RUTA / X-Bank-Id / X-Idempotency-Key / X-Timestamp / CUERPO, separados por \\n.

    Con GET el cuerpo es "" y la cadena termina en "\\n" (6 partes unidas por \\n), igual
    que la implementación de BCO3.
    """
    return "\n".join([metodo.upper(), ruta, banco_id, idempotency_key, timestamp, cuerpo])


def firmar(clave: Ed25519PrivateKey, canonica: str) -> str:
    return base64.b64encode(clave.sign(canonica.encode("utf-8"))).decode("ascii")


def cargar_clave_publica(texto: str) -> Ed25519PublicKey:
    """Acepta el formato oficial del registro (doc 06: base64 de los 32 bytes crudos) o PEM."""
    texto = texto.strip()
    if "BEGIN" in texto:
        clave = load_pem_public_key(texto.encode("utf-8"))
        if not isinstance(clave, Ed25519PublicKey):
            raise ValueError("La clave pública no es Ed25519")
        return clave
    crudos = base64.b64decode(texto, validate=True)
    if len(crudos) != 32:
        raise ValueError(f"La clave pública debe tener 32 bytes, tiene {len(crudos)}")
    return Ed25519PublicKey.from_public_bytes(crudos)


def publica_base64(clave: Ed25519PrivateKey | Ed25519PublicKey) -> str:
    """Clave pública en el formato que pide el BCP (doc 02 §1): base64 de los 32 bytes crudos."""
    publica = clave.public_key() if isinstance(clave, Ed25519PrivateKey) else clave
    return base64.b64encode(publica.public_bytes(Encoding.Raw, PublicFormat.Raw)).decode("ascii")


def verificar(clave_publica: str, canonica: str, firma_b64: str) -> bool:
    try:
        clave = cargar_clave_publica(clave_publica)
        clave.verify(base64.b64decode(firma_b64, validate=True), canonica.encode("utf-8"))
        return True
    except (InvalidSignature, ValueError):
        return False


@lru_cache
def cargar_clave_privada(ruta: Path) -> Ed25519PrivateKey:
    clave = load_pem_private_key(Path(ruta).read_bytes(), password=None)
    if not isinstance(clave, Ed25519PrivateKey):
        raise ValueError("La clave privada no es Ed25519")
    return clave


def hash_solicitud(datos: dict) -> str:
    """SHA-256 de los datos de una solicitud, para detectar CONFLICTO_IDEMPOTENCIA.

    En autorizaciones de cajero hay que excluir "pin" antes de llamar a esta función.
    """
    texto = json.dumps(datos, sort_keys=True, separators=(",", ":"), ensure_ascii=False)
    return hashlib.sha256(texto.encode("utf-8")).hexdigest()
