"""Cajero propio (X-Atm-Key) y back office (X-Admin-Key)."""

import uuid

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import select, update

from app.config import get_settings
from app.database import get_db
from app.main import app
from app.models import Cuenta, Movimiento, RetiroCajero
from app.passwords import hash_secreto
from tests.conftest import TIMEOUT

ATM = {"X-Atm-Key": "clave-atm"}
ADMIN = {"X-Admin-Key": "clave-admin"}
AUTORIZACIONES = "/cajero/autorizaciones"


@pytest.fixture
def cliente(S, monkeypatch):
    monkeypatch.setattr(get_settings(), "atm_api_key", "clave-atm")
    monkeypatch.setattr(get_settings(), "admin_api_key", "clave-admin")
    with S() as db:
        db.execute(update(Cuenta).values(pin_hash=hash_secreto("1234")))
        db.commit()

    def db():
        with S() as sesion:
            yield sesion

    app.dependency_overrides[get_db] = db
    yield TestClient(app, raise_server_exceptions=False)
    app.dependency_overrides.clear()


def _op(banco="BCO2", numero="1001", importe=100_000, pin="1234", operacion_id=None):
    return {"operacion_id": str(operacion_id or uuid.uuid4()), "banco_cuenta": banco, "numero_cuenta": numero,
            "pin": pin, "importe": importe, "moneda": "PYG"}


def _saldo(S, numero):
    with S() as db:
        return db.scalar(select(Cuenta.saldo).where(Cuenta.numero_cuenta == numero))


# --- Claves -------------------------------------------------------------------------------------
def test_rutas_del_cajero_exigen_la_clave(cliente, monkeypatch):
    assert cliente.post("/cajero/pin/validar", json={"numero_cuenta": "1001", "pin": "1234"}).status_code == 401
    r = cliente.post("/cajero/pin/validar", json={"numero_cuenta": "1001", "pin": "1234"}, headers={"X-Atm-Key": "otra"})
    assert r.status_code == 401 and r.json()["error"] == "CLAVE_API_INVALIDA"
    assert cliente.post("/cajero/pin/validar", json={"numero_cuenta": "1001", "pin": "1234"}, headers=ADMIN).status_code == 401
    monkeypatch.setattr(get_settings(), "atm_api_key", "")
    r = cliente.post("/cajero/pin/validar", json={"numero_cuenta": "1001", "pin": "1234"}, headers=ATM)
    assert r.status_code == 503  # sin configurar no se abre a nadie


def test_rutas_de_admin_exigen_la_clave(cliente):
    assert cliente.get("/admin/cuentas/1001").status_code == 401
    assert cliente.get("/admin/cuentas/1001", headers=ATM).status_code == 401
    assert cliente.get("/admin/cuentas/1001", headers=ADMIN).status_code == 200


# --- Cajero con tarjeta propia ----------------------------------------------------------------
def test_validar_pin(cliente):
    def validar(numero, pin):
        return cliente.post("/cajero/pin/validar", json={"numero_cuenta": numero, "pin": pin}, headers=ATM).json()

    assert validar("1001", "1234") == {"valido": True, "motivo_rechazo": None}
    assert validar("1001", "0000")["motivo_rechazo"] == "PIN_INCORRECTO"
    assert validar("1004", "1234")["motivo_rechazo"] == "CUENTA_INACTIVA"
    assert validar("9999", "1234")["motivo_rechazo"] == "CUENTA_NO_EXISTE"


def test_consultar_cuenta_propia_muestra_saldo(cliente):
    r = cliente.get("/cajero/cuentas/1001", params={"banco_cuenta": "BCO2"}, headers=ATM)
    assert r.json() == {"banco_id": "BCO2", "numero_cuenta": "1001", "titular": "Ana Pérez", "estado": "ACTIVA",
                        "tipo": "CUENTA_CORRIENTE", "saldo": 5_000_000}


def test_retiro_con_tarjeta_propia(cliente, S, remoto):
    op = _op()
    r = cliente.post("/cajero/operaciones", json=op, headers=ATM)
    assert r.status_code == 200 and r.json()["estado"] == "AUTORIZADO", r.text
    assert _saldo(S, "1001") == 4_900_000
    assert remoto.llamadas == []  # tarjeta propia: sin red ni firma
    r = cliente.get(f"/cajero/operaciones/{op['operacion_id']}", headers=ATM)
    assert r.json()["estado"] == "AUTORIZADO"


# --- Cajero con tarjeta de otro banco ----------------------------------------------------------
def test_tarjeta_ajena_autorizada_por_el_emisor(cliente, S, remoto):
    remoto.cargar("POST", AUTORIZACIONES, (200, {"estado": "AUTORIZADO"}))
    r = cliente.post("/cajero/operaciones", json=_op(banco="BCO1", numero="2001"), headers=ATM)
    assert r.json()["estado"] == "AUTORIZADO"
    metodo, ruta, cuerpo = remoto.llamadas[0]
    assert (metodo, ruta, cuerpo["pin"], cuerpo["banco_cuenta"]) == ("POST", AUTORIZACIONES, "1234", "BCO1")
    assert _saldo(S, "1001") == 5_000_000  # nunca se toca una cuenta propia
    with S() as db:
        retiro = db.scalar(select(RetiroCajero))
        assert retiro.estado == "AUTORIZADO" and retiro.efectivo_entregado


def test_tarjeta_ajena_pin_incorrecto(cliente, remoto):
    remoto.cargar("POST", AUTORIZACIONES, (200, {"estado": "RECHAZADO", "motivo_rechazo": "PIN_INCORRECTO"}))
    r = cliente.post("/cajero/operaciones", json=_op(banco="BCO1", numero="2001"), headers=ATM)
    assert (r.json()["estado"], r.json()["motivo_rechazo"]) == ("RECHAZADO", "PIN_INCORRECTO")


def test_tarjeta_ajena_timeout_consulta_al_emisor(cliente, remoto):
    remoto.cargar("POST", AUTORIZACIONES, TIMEOUT)
    remoto.cargar("GET", AUTORIZACIONES, (200, {"estado": "AUTORIZADO"}))
    r = cliente.post("/cajero/operaciones", json=_op(banco="BCO1", numero="2001"), headers=ATM)
    assert r.json()["estado"] == "AUTORIZADO"


def test_tarjeta_ajena_sin_respuesta_queda_pendiente_y_se_consulta_despues(cliente, remoto):
    remoto.cargar("POST", AUTORIZACIONES, TIMEOUT)
    remoto.cargar("GET", AUTORIZACIONES, TIMEOUT, (200, {"estado": "AUTORIZADO"}))
    op = _op(banco="BCO1", numero="2001")
    r = cliente.post("/cajero/operaciones", json=op, headers=ATM)
    assert r.json()["estado"] == "PENDIENTE"  # nunca RECHAZADO: no se sabe el resultado
    r = cliente.get(f"/cajero/operaciones/{op['operacion_id']}", headers=ATM)
    assert r.json()["estado"] == "AUTORIZADO"
    assert remoto.contar("POST", AUTORIZACIONES) == 1  # nunca reenvía (no guarda el PIN)


def test_tarjeta_ajena_reintento_no_vuelve_a_llamar(cliente, remoto):
    remoto.cargar("POST", AUTORIZACIONES, (200, {"estado": "AUTORIZADO"}))
    op = _op(banco="BCO1", numero="2001")
    cliente.post("/cajero/operaciones", json=op, headers=ATM)
    assert cliente.post("/cajero/operaciones", json=op, headers=ATM).json()["estado"] == "AUTORIZADO"
    assert remoto.contar("POST", AUTORIZACIONES) == 1
    r = cliente.post("/cajero/operaciones", json={**op, "importe": 1}, headers=ATM)
    assert r.status_code == 409


def test_consultar_cuenta_ajena_sin_saldo(cliente, remoto):
    remoto.cargar("GET", "/cuentas/2001", (200, {"banco_id": "BCO1", "numero_cuenta": "2001", "estado": "ACTIVA"}))
    r = cliente.get("/cajero/cuentas/2001", params={"banco_cuenta": "BCO1"}, headers=ATM)
    assert r.json()["saldo"] is None and r.json()["estado"] == "ACTIVA"


def test_banco_de_tarjeta_desconocido(cliente):
    r = cliente.post("/cajero/operaciones", json=_op(banco="BCO9"), headers=ATM)
    assert r.status_code == 400 and r.json()["error"] == "BANCO_NO_RECONOCIDO"


# --- Consulta de saldo --------------------------------------------------------------------------
def _consultar_saldo(cliente, banco="BCO2", numero="1001", pin="1234", headers=ATM):
    return cliente.post("/cajero/saldo", json={"banco_cuenta": banco, "numero_cuenta": numero, "pin": pin}, headers=headers)


def test_saldo_tarjeta_propia_con_pin_correcto(cliente, remoto):
    r = _consultar_saldo(cliente)
    assert r.status_code == 200, r.text
    assert r.json() == {"banco_id": "BCO2", "numero_cuenta": "1001", "titular": "Ana Pérez", "estado": "ACTIVA",
                        "saldo": 5_000_000, "pin_verificado": True}
    assert remoto.llamadas == []  # tarjeta propia: sin red


def test_saldo_propio_es_el_disponible(cliente, S):
    with S() as db:  # una transferencia interbancaria en curso tiene 200.000 reservados
        db.execute(update(Cuenta).where(Cuenta.numero_cuenta == "1001").values(saldo_reservado=200_000))
        db.commit()
    assert _consultar_saldo(cliente).json()["saldo"] == 4_800_000


@pytest.mark.parametrize("numero,pin,status,error", [
    ("1001", "0000", 403, "PIN_INCORRECTO"),
    ("9999", "1234", 404, "CUENTA_NO_EXISTE"),
    ("1004", "1234", 409, "CUENTA_INACTIVA"),
])
def test_saldo_tarjeta_propia_rechazos(cliente, numero, pin, status, error):
    r = _consultar_saldo(cliente, numero=numero, pin=pin)
    assert r.status_code == status and r.json()["error"] == error
    assert "saldo" not in r.json()


def test_saldo_cuenta_inactiva_con_pin_malo_dice_pin_incorrecto(cliente):
    # Mismo orden que el emisor: el estado de la cuenta no se revela sin el PIN correcto.
    assert _consultar_saldo(cliente, numero="1004", pin="0000").json()["error"] == "PIN_INCORRECTO"


def test_saldo_exige_la_clave_del_cajero(cliente):
    assert _consultar_saldo(cliente, headers={}).status_code == 401


def test_saldo_tarjeta_ajena_cuando_el_emisor_lo_informa(cliente, remoto):
    remoto.cargar("GET", "/cuentas/2001", (200, {"banco_id": "BCO1", "numero_cuenta": "2001", "estado": "ACTIVA",
                                                  "titular": "Carlos", "saldo": 750_000}))
    r = _consultar_saldo(cliente, banco="BCO1", numero="2001")
    assert r.json() == {"banco_id": "BCO1", "numero_cuenta": "2001", "titular": "Carlos", "estado": "ACTIVA",
                        "saldo": 750_000, "pin_verificado": False}
    metodo, ruta, cuerpo = remoto.llamadas[0]
    assert (metodo, ruta, cuerpo) == ("GET", "/cuentas/2001", None)  # el PIN no viaja al otro banco


@pytest.mark.parametrize("saldo", [None, "750000", True, -5, 12.5])
def test_saldo_tarjeta_ajena_no_informado_o_invalido_es_null(cliente, remoto, saldo):
    datos = {"banco_id": "BCO1", "numero_cuenta": "2001", "estado": "ACTIVA"}
    if saldo is not None:
        datos["saldo"] = saldo
    remoto.cargar("GET", "/cuentas/2001", (200, datos))
    r = _consultar_saldo(cliente, banco="BCO1", numero="2001")
    assert r.status_code == 200 and r.json()["saldo"] is None and r.json()["pin_verificado"] is False


def test_saldo_tarjeta_ajena_errores_del_emisor(cliente, remoto):
    remoto.cargar("GET", "/cuentas/2999", (404, {"error": "CUENTA_NO_EXISTE", "mensaje": "no existe"}))
    remoto.cargar("GET", "/cuentas/2500", (500, {"error": "ERROR_INTERNO", "mensaje": "Error no controlado"}))
    r = _consultar_saldo(cliente, banco="BCO1", numero="2999")
    assert r.status_code == 404 and r.json()["error"] == "CUENTA_NO_EXISTE"
    r = _consultar_saldo(cliente, banco="BCO1", numero="2500")
    assert r.status_code == 504 and r.json()["error"] == "BANCO_NO_DISPONIBLE"


def test_saldo_tarjeta_ajena_numero_con_caracteres_raros(cliente, remoto):
    r = _consultar_saldo(cliente, banco="BCO1", numero="../admin")
    assert r.status_code == 400 and remoto.llamadas == []


# --- Back office -----------------------------------------------------------------------------------
def test_alta_de_cuenta_con_saldo_inicial_queda_auditada(cliente, S):
    r = cliente.post("/admin/cuentas", headers=ADMIN, json={"documento": "7777777", "nombre": "Comercio SA",
                                                             "tipo": "CAJA_AHORRO", "saldo_inicial": 300_000, "pin": "4321"})
    assert r.status_code == 201, r.text
    numero = r.json()["numero_cuenta"]
    assert r.json()["tiene_pin"] and r.json()["saldo"] == 300_000
    with S() as db:
        mov = db.scalar(select(Movimiento))
        assert (mov.tipo, mov.origen, mov.importe) == ("CREDITO", "AJUSTE", 300_000)
    r = cliente.post("/cajero/pin/validar", json={"numero_cuenta": numero, "pin": "4321"}, headers=ATM)
    assert r.json()["valido"]


def test_alta_con_numero_repetido(cliente):
    r = cliente.post("/admin/cuentas", headers=ADMIN, json={"documento": "1000001", "nombre": "Ana", "numero_cuenta": "1001"})
    assert r.status_code == 409 and r.json()["error"] == "CUENTA_YA_EXISTE"


def test_cambiar_estado_y_pin(cliente):
    r = cliente.patch("/admin/cuentas/1001/estado", headers=ADMIN, json={"estado": "BLOQUEADA"})
    assert r.json()["estado"] == "BLOQUEADA"
    assert cliente.patch("/admin/cuentas/1001/estado", headers=ADMIN, json={"estado": "OTRO"}).status_code == 400
    assert cliente.patch("/admin/cuentas/1002/pin", headers=ADMIN, json={"pin": "12"}).status_code == 400
    assert cliente.patch("/admin/cuentas/1002/pin", headers=ADMIN, json={"pin": "5555"}).json()["tiene_pin"]
    assert cliente.patch("/admin/cuentas/9999/pin", headers=ADMIN, json={"pin": "5555"}).status_code == 404
