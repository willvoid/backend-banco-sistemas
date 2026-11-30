"""POST /cajero/autorizaciones: este banco (BCO1) como emisor. Casos 15-19 del plan de pruebas.

Saldos de ejemplo: 1001 = 5.000.000 (Ana), 1002 = 1.000.000, 1003 = 50.000.000,
1004 bloqueada, 1005 cerrada. El PIN de todas se fija en 1234.
"""

import uuid

import pytest
from sqlalchemy import func, select, update

from app.errors import ApiError
from app.models import AutorizacionCajero, ConsumoDiario, Cuenta, Movimiento
from app.passwords import hash_secreto
from app.schemas import SolicitudAutorizacionCajero, SolicitudTransferencia
from app.services.cajero import autorizar_retiro
from app.services.transferencias import transferir
from tests.conftest import en_paralelo


@pytest.fixture
def S(S):
    with S() as db:
        db.execute(update(Cuenta).values(pin_hash=hash_secreto("1234")))
        db.commit()
    return S


def _sol(numero="1001", importe=300_000, pin="1234", operacion_id=None, banco="BCO1"):
    return SolicitudAutorizacionCajero(
        operacion_id=operacion_id or uuid.uuid4(), banco_cuenta=banco, numero_cuenta=numero, pin=pin, importe=importe
    )


def _retirar(S, sol, cajero="BCO2"):
    with S() as db:
        return autorizar_retiro(db, cajero, sol)


def _saldo(S, numero):
    with S() as db:
        return db.scalar(select(Cuenta.saldo).where(Cuenta.numero_cuenta == numero))


def test_caso15_retiro_desde_cajero_de_otro_banco(S):
    a = _retirar(S, _sol())
    assert a.estado == "AUTORIZADO" and a.banco_cajero == "BCO2"
    assert _saldo(S, "1001") == 4_700_000
    with S() as db:
        mov = db.scalar(select(Movimiento))
        assert (mov.tipo, mov.origen, mov.importe) == ("DEBITO", "AUTORIZACION_CAJERO", 300_000)
        assert db.scalar(select(ConsumoDiario.total)) == 300_000


def test_caso16_pin_incorrecto(S):
    a = _retirar(S, _sol(pin="9999"))
    assert (a.estado, a.motivo_rechazo) == ("RECHAZADO", "PIN_INCORRECTO")
    assert _saldo(S, "1001") == 5_000_000


def test_cuenta_sin_pin_cargado_es_pin_incorrecto(S):
    with S() as db:
        db.execute(update(Cuenta).where(Cuenta.numero_cuenta == "1001").values(pin_hash=None))
        db.commit()
    assert _retirar(S, _sol()).motivo_rechazo == "PIN_INCORRECTO"


def test_caso17_importe_mayor_al_limite_de_retiro(S):
    a = _retirar(S, _sol(numero="1003", importe=1_500_001))
    assert (a.estado, a.motivo_rechazo) == ("RECHAZADO", "LIMITE_EXCEDIDO")
    assert _retirar(S, _sol(numero="1003", importe=1_500_000)).estado == "AUTORIZADO"


def test_caso18_limite_diario_combinado_tras_una_transferencia(S):
    with S() as db:
        transferir(db, 3, SolicitudTransferencia(cuenta_origen="1003", banco_destino="BCO1", cuenta_destino="1001", importe=9_000_000), "k")
    a = _retirar(S, _sol(numero="1003", importe=1_000_001))
    assert (a.estado, a.motivo_rechazo) == ("RECHAZADO", "LIMITE_EXCEDIDO")
    assert _retirar(S, _sol(numero="1003", importe=1_000_000)).estado == "AUTORIZADO"


def test_caso19_reintento_misma_operacion_no_debita_dos_veces(S):
    sol = _sol()
    a1, a2 = _retirar(S, sol), _retirar(S, sol)
    assert a1.id == a2.id
    assert _saldo(S, "1001") == 4_700_000


def test_reintento_simultaneo_debita_una_vez(S):
    sol = _sol(importe=100_000)
    r = en_paralelo([lambda: _retirar(S, sol).id] * 4)
    assert len(set(r)) == 1, r
    assert _saldo(S, "1001") == 4_900_000


def test_misma_operacion_con_otro_importe_es_conflicto(S):
    sol = _sol()
    _retirar(S, sol)
    with pytest.raises(ApiError) as e:
        _retirar(S, _sol(operacion_id=sol.operacion_id, importe=1))
    assert e.value.error == "CONFLICTO_IDEMPOTENCIA"


def test_misma_operacion_con_otro_pin_no_es_conflicto(S):
    # El PIN no entra al hash (no se guarda): repetir con otro PIN devuelve el resultado original.
    sol = _sol()
    _retirar(S, sol)
    assert _retirar(S, _sol(operacion_id=sol.operacion_id, pin="0000")).estado == "AUTORIZADO"


@pytest.mark.parametrize(
    "numero,importe,motivo",
    [("9999", 1_000, "CUENTA_NO_EXISTE"), ("1004", 1_000, "CUENTA_INACTIVA"), ("1005", 1_000, "CUENTA_INACTIVA"),
     ("1002", 1_000_001, "FONDOS_INSUFICIENTES")],
)
def test_rechazos(S, numero, importe, motivo):
    importe_ok = min(importe, 1_500_000)
    a = _retirar(S, _sol(numero=numero, importe=importe_ok))
    assert (a.estado, a.motivo_rechazo) == ("RECHAZADO", motivo)


def test_dos_retiros_simultaneos_que_no_alcanzan(S):
    r = en_paralelo([lambda: _retirar(S, _sol(numero="1002", importe=700_000)).estado] * 2)
    assert sorted(r) == ["AUTORIZADO", "RECHAZADO"]
    assert _saldo(S, "1002") == 300_000


def test_cuenta_de_otro_banco_es_solicitud_invalida(S):
    with pytest.raises(ApiError) as e:
        _retirar(S, _sol(banco="BCO3"))
    assert e.value.error == "SOLICITUD_INVALIDA"


def test_el_pin_no_queda_guardado(S):
    _retirar(S, _sol(pin="1234"))
    with S() as db:
        a = db.scalar(select(AutorizacionCajero))
        assert "1234" not in (a.request_hash or "")
        assert db.scalar(select(func.count()).select_from(AutorizacionCajero)) == 1
