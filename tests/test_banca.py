"""Banca personal: registro, perfil, cuentas, alias, movimientos, bancos y destinos.

Titulares de ejemplo: 1 = Ana (1001, 1004), 2 = Bruno (1002, 1005), 3 = Carla (1003).
"""

import uuid

import pytest
from fastapi import Depends
from fastapi.testclient import TestClient
from sqlalchemy import select, update
from sqlalchemy.orm import Session

from app.auth import usuario_actual
from app.config import get_settings
from app.database import get_db
from app.main import app
from app.models import Banco, Cuenta, Usuario
from app.passwords import hash_secreto
from app.schemas import SolicitudAutorizacionCajero, SolicitudCredito, SolicitudTransferencia
from app.services.cajero import autorizar_retiro
from app.services.creditos import acreditar
from app.services.transferencias import transferir


@pytest.fixture
def cliente(S, monkeypatch):
    """Cliente HTTP contra banco_test. `como(titular)` simula la sesión de ese titular."""
    monkeypatch.setattr(get_settings(), "jwt_secret", "s" * 40)
    with S() as db:
        db.add_all([Usuario(titular_id=t, password_hash="x") for t in (1, 2, 3)])
        db.commit()

    def db():
        with S() as sesion:
            yield sesion

    app.dependency_overrides[get_db] = db
    c = TestClient(app, raise_server_exceptions=False)

    def como(titular_id):
        # Usa la misma sesión de base que el endpoint, como el usuario_actual real.
        def usuario(sesion: Session = Depends(get_db)):
            return sesion.scalar(select(Usuario).where(Usuario.titular_id == titular_id))

        app.dependency_overrides[usuario_actual] = usuario
        return c

    c.como = como
    yield c
    app.dependency_overrides.clear()


# --- Registro y perfil --------------------------------------------------------------------------
def test_registro_crea_cliente_cuenta_y_sesion(cliente):
    r = cliente.post("/auth/registro", json={"documento": "4567890", "nombre": "María Bogado", "password": "clave-segura-1",
                                             "email": "maria@example.com", "tipo_cuenta": "CAJA_AHORRO"})
    assert r.status_code == 201, r.text
    datos = r.json()
    assert len(datos["numero_cuenta"]) == 9 and datos["access_token"]
    perfil = cliente.get("/auth/me", headers={"Authorization": "Bearer " + datos["access_token"]})
    assert perfil.status_code == 200, perfil.text
    assert perfil.json()["email"] == "maria@example.com"
    assert perfil.json()["cuentas"][0] == {"numero_cuenta": datos["numero_cuenta"], "tipo": "CAJA_AHORRO",
                                           "alias": None, "estado": "ACTIVA", "saldo": 0, "saldo_disponible": 0}


def test_registro_con_documento_existente_se_rechaza(cliente):
    r = cliente.post("/auth/registro", json={"documento": "1000001", "nombre": "Otra", "password": "clave-segura-1"})
    assert r.status_code == 409 and r.json()["error"] == "DOCUMENTO_REGISTRADO"


@pytest.mark.parametrize("campo,valor", [("documento", "12a45"), ("password", "corta"), ("email", "no-es-email")])
def test_registro_valida_campos(cliente, campo, valor):
    cuerpo = {"documento": "4567890", "nombre": "X", "password": "clave-segura-1", campo: valor}
    assert cliente.post("/auth/registro", json=cuerpo).status_code == 400


def test_actualizar_perfil(cliente):
    r = cliente.como(1).patch("/auth/me", json={"nombre": "Ana P. Pérez", "email": "ana@example.com", "telefono": " "})
    assert r.status_code == 200
    assert (r.json()["nombre"], r.json()["email"], r.json()["telefono"]) == ("Ana P. Pérez", "ana@example.com", None)


def test_abrir_cuentas_hasta_cinco(cliente):
    c = cliente.como(1)  # Ana ya tiene 2
    for _ in range(3):
        r = c.post("/auth/me/cuentas", json={"tipo": "CAJA_AHORRO"})
        assert r.status_code == 201 and r.json()["tipo"] == "CAJA_AHORRO"
    r = c.post("/auth/me/cuentas", json={"tipo": "CUENTA_CORRIENTE"})
    assert r.status_code == 409 and r.json()["error"] == "LIMITE_CUENTAS"


# --- Alias ----------------------------------------------------------------------------------------
def test_alias(cliente):
    assert cliente.como(1).patch("/cuentas/1001/alias", json={"alias": "ana.perez"}).json()["alias"] == "ana.perez"
    r = cliente.como(2).patch("/cuentas/1002/alias", json={"alias": "ana.perez"})
    assert r.status_code == 409 and r.json()["error"] == "ALIAS_EN_USO"
    assert cliente.como(1).patch("/cuentas/1001/alias", json={"alias": "Con Espacios"}).status_code == 400
    assert cliente.como(1).patch("/cuentas/1002/alias", json={"alias": "ajena"}).status_code == 404


# --- Bancos y destino ---------------------------------------------------------------------------
def test_bancos_con_el_propio_primero(cliente, S):
    with S() as db:
        db.execute(update(Banco).where(Banco.banco_id == "BCO1").values(nombre="Banco Familiar"))
        db.commit()
    r = cliente.get("/bancos")
    assert [b["banco_id"] for b in r.json()] == ["BCO1", "BCO2", "BCO3", "BCO4"]
    assert r.json()[0]["nombre"] == "Banco Familiar"


def test_resolver_destino_local_por_alias_y_numero(cliente, S):
    with S() as db:
        db.execute(update(Cuenta).where(Cuenta.numero_cuenta == "1002").values(alias="bruno"))
        db.commit()
    c = cliente.como(1)
    for ident in ("bruno", "1002"):
        r = c.get("/transferencias/resolver-destino", params={"banco": "BCO1", "identificador": ident})
        assert r.json() == {"banco": "BCO1", "numero_cuenta": "1002", "titular": "Bruno Gómez", "activa": True}
    r = c.get("/transferencias/resolver-destino", params={"banco": "BCO1", "identificador": "nadie"})
    assert r.status_code == 404


def test_resolver_destino_remoto(cliente, remoto):
    remoto.cargar("GET", "/cuentas/2001", (200, {"banco_id": "BCO2", "numero_cuenta": "2001", "estado": "ACTIVA", "titular": "Carlos"}))
    remoto.cargar("GET", "/cuentas/2999", (404, {"error": "CUENTA_NO_EXISTE", "mensaje": "no existe"}))
    c = cliente.como(1)
    r = c.get("/transferencias/resolver-destino", params={"banco": "BCO2", "identificador": "2001"})
    assert r.json() == {"banco": "BCO2", "numero_cuenta": "2001", "titular": "Carlos", "activa": True}
    r = c.get("/transferencias/resolver-destino", params={"banco": "BCO2", "identificador": "2999"})
    assert r.status_code == 404 and r.json()["error"] == "CUENTA_NO_EXISTE"
    r = c.get("/transferencias/resolver-destino", params={"banco": "BCO2", "identificador": "un alias"})
    assert r.status_code == 400


def test_resolver_destino_sin_respuesta_es_504(cliente, remoto):
    r = cliente.como(1).get("/transferencias/resolver-destino", params={"banco": "BCO2", "identificador": "2001"})
    assert r.status_code == 504 and r.json()["error"] == "BANCO_NO_DISPONIBLE"


# --- Movimientos --------------------------------------------------------------------------------
def _cargar_historial(S):
    with S() as db:
        db.execute(update(Cuenta).values(pin_hash=hash_secreto("1234")))
        db.commit()
        transferir(db, 1, SolicitudTransferencia(cuenta_origen="1001", banco_destino="BCO1", cuenta_destino="1002", importe=1000, concepto="almuerzo"), "k1")
        transferir(db, 2, SolicitudTransferencia(cuenta_origen="1002", banco_destino="BCO1", cuenta_destino="1001", importe=500), "k2")
        acreditar(db, "BCO2", SolicitudCredito(transfer_id=uuid.uuid4(), cuenta_destino="1001", banco_origen="BCO2", cuenta_origen="2001", importe=7000, moneda="PYG"))
        acreditar(db, "BCO2", SolicitudCredito(transfer_id=uuid.uuid4(), cuenta_destino="1004", banco_origen="BCO2", cuenta_origen="2001", importe=9, moneda="PYG"))
        autorizar_retiro(db, "BCO3", SolicitudAutorizacionCajero(operacion_id=uuid.uuid4(), banco_cuenta="BCO1", numero_cuenta="1001", pin="1234", importe=20000))


def test_movimientos_con_direccion(cliente, S):
    _cargar_historial(S)
    r = cliente.como(1).get("/cuentas/1001/movimientos")
    assert r.status_code == 200, r.text
    vistos = [(m["tipo"], m["direccion"], m["importe"]) for m in r.json()["movimientos"]]
    assert vistos == [
        ("RETIRO_CAJERO", "SALIENTE", 20000),
        ("CREDITO_INTERBANCARIO", "ENTRANTE", 7000),
        ("TRANSFERENCIA_INTERNA", "ENTRANTE", 500),
        ("TRANSFERENCIA_INTERNA", "SALIENTE", 1000),
    ]
    assert r.json()["movimientos"][-1]["concepto"] == "almuerzo"
    assert r.json()["movimientos"][1]["cuenta_contraparte"] == "2001"


def test_movimientos_excluye_creditos_rechazados(cliente, S):
    _cargar_historial(S)
    assert cliente.como(1).get("/cuentas/1004/movimientos").json()["movimientos"] == []


def test_movimientos_paginados_sin_repetir(cliente, S):
    _cargar_historial(S)
    c = cliente.como(1)
    p1 = c.get("/cuentas/1001/movimientos", params={"limite": 3}).json()
    assert len(p1["movimientos"]) == 3 and p1["siguiente_cursor"]
    p2 = c.get("/cuentas/1001/movimientos", params={"limite": 3, "cursor": p1["siguiente_cursor"]}).json()
    assert len(p2["movimientos"]) == 1 and p2["siguiente_cursor"] is None
    ids = [m["id"] for m in p1["movimientos"] + p2["movimientos"]]
    assert len(set(ids)) == 4


def test_movimientos_filtro_y_permisos(cliente, S):
    _cargar_historial(S)
    c = cliente.como(1)
    r = c.get("/cuentas/1001/movimientos", params={"tipo": "RETIRO_CAJERO"})
    assert [m["tipo"] for m in r.json()["movimientos"]] == ["RETIRO_CAJERO"]
    assert c.get("/cuentas/1002/movimientos").status_code == 404
    assert c.get("/cuentas/1001/movimientos", params={"cursor": "basura"}).status_code == 400
