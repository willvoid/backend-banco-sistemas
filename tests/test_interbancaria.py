"""Transferencia interbancaria saliente (este banco BCO1 como origen) con el destino simulado.

Casos 6 a 11 del plan de pruebas, más reconciliación. Ana (titular 1) tiene la 1001 con
5.000.000; Carla (titular 3) la 1003 con 50.000.000.
"""

import uuid

import httpx
import pytest
from fastapi.testclient import TestClient
from sqlalchemy import func, select, update

from app.auth import usuario_actual
from app.config import get_settings
from app.database import get_db
from app.errors import ApiError
from app.main import app
from app.models import ConsumoDiario, Cuenta, Movimiento, Transferencia, Usuario
from app.schemas import SolicitudTransferencia
from app.services import reconciliacion
from app.services.transferencias import reconciliar, transferir
from tests.conftest import TIMEOUT

ANA, CARLA = 1, 3
CREDITOS = "/interbancario/creditos"
ACREDITADO = (200, {"transfer_id": "x", "estado": "ACREDITADO"})


def _sol(origen="1001", importe=150_000, banco="BCO2", destino="2001"):
    return SolicitudTransferencia(cuenta_origen=origen, banco_destino=banco, cuenta_destino=destino, importe=importe)


def _transferir(S, sol, titular=ANA, clave=None):
    with S() as db:
        return transferir(db, titular, sol, clave or str(uuid.uuid4()))


def _cuenta(S, numero="1001"):
    with S() as db:
        return db.scalar(select(Cuenta).where(Cuenta.numero_cuenta == numero))


def _consumo(S):
    with S() as db:
        return db.scalar(select(func.coalesce(func.sum(ConsumoDiario.total), 0)))


def _tipos_movimiento(S):
    with S() as db:
        return [m.tipo for m in db.scalars(select(Movimiento).order_by(Movimiento.id))]


# --- Casos del plan -----------------------------------------------------------------------------
def test_caso6_exitosa_debita_en_origen(S, remoto):
    remoto.cargar("POST", CREDITOS, ACREDITADO)
    t = _transferir(S, _sol())
    assert t.estado == "COMPLETADA" and t.tipo == "INTERBANCARIA"
    c = _cuenta(S)
    assert (c.saldo, c.saldo_reservado) == (4_850_000, 0)
    assert _tipos_movimiento(S) == ["RESERVA", "DEBITO_RESERVA"]
    metodo, ruta, cuerpo = remoto.llamadas[0]
    assert cuerpo == {
        "transfer_id": t.transfer_id, "cuenta_destino": "2001", "banco_origen": "BCO1",
        "cuenta_origen": "1001", "importe": 150_000, "moneda": "PYG", "concepto": None,
    }


def test_caso7_destino_rechaza_libera_reserva_y_cupo(S, remoto):
    remoto.cargar("POST", CREDITOS, (200, {"estado": "RECHAZADO", "motivo_rechazo": "CUENTA_NO_EXISTE"}))
    t = _transferir(S, _sol())
    assert (t.estado, t.motivo_rechazo) == ("FALLIDA", "CUENTA_NO_EXISTE")
    c = _cuenta(S)
    assert (c.saldo, c.saldo_reservado) == (5_000_000, 0)
    assert _consumo(S) == 0  # una transferencia fallida no ocupa el límite diario
    assert _tipos_movimiento(S) == ["RESERVA", "LIBERACION_RESERVA"]


def test_caso8_fondos_insuficientes_no_contacta_al_destino(S, remoto):
    with pytest.raises(ApiError) as e:
        _transferir(S, _sol(importe=5_000_001))
    assert e.value.error == "FONDOS_INSUFICIENTES"
    assert remoto.llamadas == []


def test_caso9_limite_diario_cuenta_las_reservas_en_curso(S, remoto):
    remoto.cargar("POST", CREDITOS, TIMEOUT)
    remoto.cargar("GET", CREDITOS, TIMEOUT)
    t = _transferir(S, _sol(origen="1003", importe=9_000_000), titular=CARLA)
    assert t.estado == "PENDIENTE"
    with pytest.raises(ApiError) as e:
        _transferir(S, _sol(origen="1003", importe=1_000_001), titular=CARLA)
    assert e.value.error == "LIMITE_EXCEDIDO"


def test_caso10_reintento_con_la_misma_clave_no_reenvia(S, remoto):
    remoto.cargar("POST", CREDITOS, ACREDITADO)
    clave = str(uuid.uuid4())
    t1, t2 = _transferir(S, _sol(), clave=clave), _transferir(S, _sol(), clave=clave)
    assert t1.transfer_id == t2.transfer_id
    assert remoto.contar("POST", CREDITOS) == 1
    assert _cuenta(S).saldo == 4_850_000


def test_caso11_timeout_consulta_antes_de_decidir(S, remoto):
    remoto.cargar("POST", CREDITOS, TIMEOUT)
    remoto.cargar("GET", CREDITOS, (200, {"estado": "ACREDITADO"}))
    t = _transferir(S, _sol())
    assert t.estado == "COMPLETADA"
    assert remoto.contar("GET", CREDITOS) == 1
    assert remoto.contar("POST", CREDITOS) == 1  # no reintentó a ciegas


# --- Resultados ambiguos y reconciliación ---------------------------------------------------------
def test_sin_respuesta_queda_pendiente_con_la_plata_reservada(S, remoto):
    remoto.cargar("POST", CREDITOS, TIMEOUT)
    remoto.cargar("GET", CREDITOS, TIMEOUT)
    t = _transferir(S, _sol())
    assert t.estado == "PENDIENTE" and t.proximo_reintento_en is not None
    c = _cuenta(S)
    assert (c.saldo, c.saldo_reservado, c.saldo_disponible) == (5_000_000, 150_000, 4_850_000)


def test_reconciliacion_resuelve_una_pendiente(S, remoto):
    remoto.cargar("POST", CREDITOS, TIMEOUT)
    remoto.cargar("GET", CREDITOS, TIMEOUT, (200, {"estado": "ACREDITADO"}))
    t = _transferir(S, _sol())
    assert t.estado == "PENDIENTE"
    with S() as db:
        assert reconciliar(db, t.id).estado == "COMPLETADA"
    c = _cuenta(S)
    assert (c.saldo, c.saldo_reservado) == (4_850_000, 0)


def test_destino_sin_registro_se_reenvia(S, remoto):
    remoto.cargar("POST", CREDITOS, TIMEOUT, ACREDITADO)
    remoto.cargar("GET", CREDITOS, (404, {"error": "NO_ENCONTRADO", "mensaje": "no existe"}))
    t = _transferir(S, _sol())
    assert t.estado == "COMPLETADA"
    assert remoto.contar("POST", CREDITOS) == 2


def test_tras_los_reintentos_sin_registro_en_destino_queda_fallida(S, remoto, monkeypatch):
    monkeypatch.setattr(get_settings(), "reconciliacion_max_intentos", 2)
    remoto.cargar("POST", CREDITOS, TIMEOUT)
    remoto.cargar("GET", CREDITOS, (404, {"error": "NO_ENCONTRADO", "mensaje": "no existe"}))
    t = _transferir(S, _sol())
    assert t.estado == "PENDIENTE"
    with S() as db:
        t = reconciliar(db, t.id)
    assert (t.estado, t.motivo_rechazo) == ("FALLIDA", "NO_ENCONTRADO")
    assert _cuenta(S).saldo_reservado == 0


def test_error_500_del_destino_es_ambiguo(S, remoto):
    remoto.cargar("POST", CREDITOS, (500, {"error": "ERROR_INTERNO", "mensaje": "x"}))
    remoto.cargar("GET", CREDITOS, (200, {"estado": "ACREDITADO"}))
    assert _transferir(S, _sol()).estado == "COMPLETADA"


def test_error_de_protocolo_del_destino_falla_sin_debitar(S, remoto):
    remoto.cargar("POST", CREDITOS, (401, {"error": "FIRMA_INVALIDA", "mensaje": "x"}))
    t = _transferir(S, _sol())
    assert (t.estado, t.motivo_rechazo) == ("FALLIDA", "FIRMA_INVALIDA")
    assert _cuenta(S).saldo == 5_000_000


def test_motivo_desconocido_del_destino_no_rompe_la_base(S, remoto):
    remoto.cargar("POST", CREDITOS, (200, {"estado": "RECHAZADO", "motivo_rechazo": "INVENTADO"}))
    t = _transferir(S, _sol())
    assert (t.estado, t.motivo_rechazo) == ("FALLIDA", None)


def test_job_reconcilia_pendientes_vencidas(S, remoto, monkeypatch):
    remoto.cargar("POST", CREDITOS, TIMEOUT)
    remoto.cargar("GET", CREDITOS, TIMEOUT, (200, {"estado": "ACREDITADO"}))
    t = _transferir(S, _sol())
    with S() as db:  # se adelanta el próximo reintento para no esperar el backoff
        db.execute(update(Transferencia).values(proximo_reintento_en=None))
        db.commit()
    monkeypatch.setattr(reconciliacion, "SessionLocal", S)
    assert reconciliacion.reconciliar_pendientes() == 1
    with S() as db:
        assert db.get(Transferencia, t.id).estado == "COMPLETADA"


def test_reconciliar_dos_veces_no_debita_dos_veces(S, remoto):
    remoto.cargar("POST", CREDITOS, TIMEOUT)
    remoto.cargar("GET", CREDITOS, TIMEOUT, (200, {"estado": "ACREDITADO"}))
    t = _transferir(S, _sol())
    with S() as db:
        reconciliar(db, t.id)
        reconciliar(db, t.id)
    assert _cuenta(S).saldo == 4_850_000


# --- Validaciones previas ----------------------------------------------------------------------
def test_banco_desconocido(S, remoto):
    with pytest.raises(ApiError) as e:
        _transferir(S, _sol(banco="BCO9"))
    assert e.value.error == "BANCO_NO_RECONOCIDO"


def test_sin_clave_privada_no_reserva_nada(S, remoto, monkeypatch, tmp_path):
    monkeypatch.setattr(get_settings(), "private_key_path", tmp_path / "no-existe.pem")
    with pytest.raises(ApiError) as e:
        _transferir(S, _sol())
    assert e.value.error == "SERVICIO_NO_CONFIGURADO"
    assert _cuenta(S).saldo_reservado == 0


def test_cuenta_ajena(S, remoto):
    with pytest.raises(ApiError) as e:
        _transferir(S, _sol(origen="1003"), titular=ANA)
    assert e.value.error == "PROHIBIDO"


# --- Endpoints -----------------------------------------------------------------------------------
@pytest.fixture
def cliente(S):
    def db():
        with S() as sesion:
            yield sesion

    app.dependency_overrides[get_db] = db
    app.dependency_overrides[usuario_actual] = lambda: Usuario(id=1, titular_id=ANA)
    yield TestClient(app, raise_server_exceptions=False)
    app.dependency_overrides.clear()


def test_endpoints_crear_consultar_y_reconciliar(S, remoto, cliente):
    remoto.cargar("POST", CREDITOS, TIMEOUT)
    remoto.cargar("GET", CREDITOS, TIMEOUT, (200, {"estado": "ACREDITADO"}))
    cuerpo = {"cuenta_origen": "1001", "banco_destino": "BCO2", "cuenta_destino": "2001", "importe": 1000, "concepto": "pago"}
    r = cliente.post("/transferencias", json=cuerpo, headers={"Idempotency-Key": "k1"})
    assert r.status_code == 200 and r.json()["estado"] == "PENDIENTE", r.text
    tid = r.json()["transfer_id"]

    r = cliente.get(f"/transferencias/{tid}")
    assert r.status_code == 200 and r.json()["concepto"] == "pago"

    r = cliente.post(f"/transferencias/{tid}/reconciliar")
    assert r.status_code == 200 and r.json()["estado"] == "COMPLETADA"
    assert cliente.post(f"/transferencias/{tid}/reconciliar").status_code == 409  # ya resuelta


def test_endpoint_no_muestra_transferencias_de_otro(S, remoto, cliente):
    remoto.cargar("POST", CREDITOS, ACREDITADO)
    t = _transferir(S, _sol(origen="1003"), titular=CARLA)
    assert cliente.get(f"/transferencias/{t.transfer_id}").status_code == 404


def test_respuesta_ilegible_del_destino_es_ambigua(S, remoto, monkeypatch):
    def html(*_a, **_k):
        return httpx.Response(502, text="<html>proxy</html>", request=httpx.Request("POST", "http://x"))

    monkeypatch.setattr("app.services.remoto.llamar_banco", html)
    assert _transferir(S, _sol()).estado == "PENDIENTE"
