"""Genera el par de claves Ed25519 de este banco en keys/. Uso: python -m scripts.generar_claves

La clave PRIVADA no se comparte con nadie. La PÚBLICA se entrega al BCP simulado en el
formato oficial (doc 02 §1, doc 06): base64 de los 32 bytes crudos, que queda en
keys/publica.b64. Con --mostrar solo imprime la pública de una clave ya generada.
"""

import sys
from pathlib import Path

from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey

from app.firma import cargar_clave_privada, publica_base64

DESTINO = Path("keys")


def main() -> int:
    privada = DESTINO / "privada.pem"
    if "--mostrar" in sys.argv:
        print(publica_base64(cargar_clave_privada(privada)))
        return 0
    if privada.exists():
        print(f"Ya existe {privada}; no se sobrescribe. Borrala a mano si querés regenerarla.")
        print(f"Clave pública (base64, para el BCP): {publica_base64(cargar_clave_privada(privada))}")
        return 1
    DESTINO.mkdir(exist_ok=True)
    clave = Ed25519PrivateKey.generate()
    privada.write_bytes(
        clave.private_bytes(
            serialization.Encoding.PEM,
            serialization.PrivateFormat.PKCS8,
            serialization.NoEncryption(),
        )
    )
    (DESTINO / "publica.pem").write_bytes(
        clave.public_key().public_bytes(
            serialization.Encoding.PEM, serialization.PublicFormat.SubjectPublicKeyInfo
        )
    )
    (DESTINO / "publica.b64").write_text(publica_base64(clave) + "\n", encoding="ascii")
    print(f"Clave privada: {privada}  (no compartir)")
    print(f"Clave pública para el BCP (base64 de 32 bytes, también en {DESTINO / 'publica.b64'}):")
    print(publica_base64(clave))
    return 0


if __name__ == "__main__":
    sys.exit(main())
