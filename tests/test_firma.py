import base64

from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey

from app.firma import cadena_canonica, firmar, hash_solicitud, verificar


def _par():
    clave = Ed25519PrivateKey.generate()
    pem = clave.public_key().public_bytes(
        serialization.Encoding.PEM, serialization.PublicFormat.SubjectPublicKeyInfo
    )
    return clave, pem.decode()


def test_cadena_canonica_tiene_el_formato_del_contrato():
    c = cadena_canonica("post", "/interbancario/creditos", "BCO1", "k1", "2026-10-26T14:32:10Z", '{"a":1}')
    assert c.split("\n") == [
        "POST", "/interbancario/creditos", "BCO1", "k1", "2026-10-26T14:32:10Z", '{"a":1}'
    ]


def test_firma_valida_y_alterada():
    clave, pem = _par()
    canonica = cadena_canonica("GET", "/cuentas/1001", "BCO1", "k1", "2026-10-26T14:32:10Z", "")
    firma = firmar(clave, canonica)
    assert verificar(pem, canonica, firma)
    assert not verificar(pem, canonica.replace("1001", "1002"), firma)


def test_firma_de_otro_banco_no_verifica():
    clave, _ = _par()
    _, pem_ajena = _par()
    canonica = cadena_canonica("GET", "/x", "BCO1", "k", "t", "")
    assert not verificar(pem_ajena, canonica, firmar(clave, canonica))


def test_firma_basura_no_lanza_excepcion():
    _, pem = _par()
    assert not verificar(pem, "x", "esto no es base64 !!")
    assert not verificar("no es un pem", "x", "AAAA")


def test_hash_solicitud_no_depende_del_orden_de_claves():
    assert hash_solicitud({"a": 1, "b": 2}) == hash_solicitud({"b": 2, "a": 1})
    assert hash_solicitud({"a": 1}) != hash_solicitud({"a": 2})


def test_verifica_con_clave_publica_en_formato_oficial_base64():
    # Doc 02 §1 / doc 06: la clave pública se intercambia como base64 de los 32 bytes crudos.
    from app.firma import cargar_clave_publica, publica_base64

    clave, pem = _par()
    b64 = publica_base64(clave)
    assert len(base64.b64decode(b64)) == 32
    canonica = cadena_canonica("POST", "/x", "BCO2", "k", "t", "{}")
    firma = firmar(clave, canonica)
    assert verificar(b64, canonica, firma) and verificar(pem, canonica, firma)
    assert publica_base64(cargar_clave_publica(pem)) == b64


def test_clave_publica_de_tamano_incorrecto_no_verifica():
    clave, _ = _par()
    canonica = cadena_canonica("GET", "/x", "BCO2", "k", "t", "")
    assert not verificar(base64.b64encode(b"corta").decode(), canonica, firmar(clave, canonica))


def test_cadena_canonica_de_get_termina_en_salto_de_linea():
    # Igual que BCO3: 6 partes unidas por \n, la última (cuerpo) vacía.
    assert cadena_canonica("GET", "/cuentas/1", "BCO3", "k", "t", "").endswith("t\n")
