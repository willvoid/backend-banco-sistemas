"""Retiros de cajero.

Banco EMISOR (doc 03 §2, POST /cajero/autorizaciones): un cajero de cualquier banco pide
autorizar y debitar un retiro sobre una cuenta de este banco. Valida en el orden del doc 03:
cuenta existe, PIN, cuenta activa, tope por retiro, límite diario combinado y saldo. Siempre
responde 200 con AUTORIZADO o RECHAZADO + motivo. Idempotente por (banco del cajero,
operacion_id); el request_hash se calcula SIN el PIN.

Cajero PROPIO (rutas /cajero/... con X-Atm-Key): la interfaz del cajero de este banco.
  - Tarjeta propia: se resuelve en el acto con la misma lógica de emisor, sin red.
  - Tarjeta ajena: este banco firma y llama al emisor. Se registra la intención en
    retiros_cajero antes de llamar. Sin respuesta se consulta el estado; nunca se reenvía
    solo, porque reenviar exigiría guardar el PIN.
"""

from datetime import datetime, timedelta, timezone

from sqlalchemy import select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from app.config import get_settings
from app.errors import ApiError, codigo_catalogo
from app.firma import hash_solicitud
from app.models import AutorizacionCajero, Cuenta, RetiroCajero
from app.passwords import verificar_secreto
from app.schemas import CuentaCajeroOut, PinValidarOut, SaldoCajeroOut, SolicitudAutorizacionCajero
from app.services import remoto
from app.services.comun import (
    NUMERO_REMOTO,
    banco_registrado,
    bloquear_cuenta,
    config_banco,
    consumo_bloqueado,
    evento,
    exigir_clave_privada,
    fecha_local,
    movimiento,
    sumar_consumo,
    validar_limites,
)

RESUELTOS = ("AUTORIZADO", "RECHAZADO")


# --- Banco emisor ------------------------------------------------------------------------------
def autorizar_retiro(db: Session, banco_cajero: str, datos: SolicitudAutorizacionCajero) -> AutorizacionCajero:
    if datos.banco_cuenta != get_settings().banco_id:
        raise ApiError("SOLICITUD_INVALIDA", "banco_cuenta no corresponde a este banco")

    operacion_id = str(datos.operacion_id)
    request_hash = hash_solicitud(datos.model_dump(mode="json", exclude={"pin"}))
    previa = _buscar_autorizacion(db, banco_cajero, operacion_id, request_hash)
    if previa is not None:
        return previa

    try:
        autorizacion = _registrar_autorizacion(db, banco_cajero, datos, operacion_id, request_hash)
        db.commit()
    except IntegrityError:
        # El mismo retiro llegó dos veces a la vez y el otro ganó: nada de este se aplicó.
        db.rollback()
        previa = _buscar_autorizacion(db, banco_cajero, operacion_id, request_hash)
        if previa is None:
            raise
        return previa
    except BaseException:
        db.rollback()
        raise
    return autorizacion


def consultar_autorizacion(db: Session, banco_cajero: str, operacion_id: str) -> AutorizacionCajero:
    """Estado de una autorización ya pedida. Cada banco dueño de cajero solo ve las suyas."""
    aut = db.scalar(
        select(AutorizacionCajero).where(
            AutorizacionCajero.banco_cajero == banco_cajero,
            AutorizacionCajero.operacion_id == operacion_id,
        )
    )
    if aut is None:
        raise ApiError("NO_ENCONTRADO", "No hay registro de esa operacion_id")
    return aut


def _buscar_autorizacion(db: Session, banco_cajero: str, operacion_id: str, request_hash: str) -> AutorizacionCajero | None:
    previa = db.scalar(
        select(AutorizacionCajero).where(
            AutorizacionCajero.banco_cajero == banco_cajero,
            AutorizacionCajero.operacion_id == operacion_id,
        )
    )
    if previa is not None and previa.request_hash != request_hash:
        raise ApiError("CONFLICTO_IDEMPOTENCIA", "Esa operacion_id ya se usó con otros datos")
    return previa


def _registrar_autorizacion(
    db: Session, banco_cajero: str, datos: SolicitudAutorizacionCajero, operacion_id: str, request_hash: str
) -> AutorizacionCajero:
    cuenta = bloquear_cuenta(db, datos.numero_cuenta)
    cfg = config_banco(db)
    fecha = fecha_local(cfg)
    consumo = None

    if cuenta is None:
        motivo = "CUENTA_NO_EXISTE"
    elif not cuenta.pin_hash or not verificar_secreto(datos.pin, cuenta.pin_hash):
        motivo = "PIN_INCORRECTO"
    elif cuenta.estado != "ACTIVA":
        motivo = "CUENTA_INACTIVA"
    else:
        consumo = consumo_bloqueado(db, cuenta.id, fecha)
        usado_hoy = consumo.total if consumo else 0
        motivo = validar_limites(cfg, cuenta, datos.importe, cfg.max_retiro_cajero, usado_hoy)

    aut = AutorizacionCajero(
        operacion_id=operacion_id,
        banco_cajero=banco_cajero,
        numero_cuenta=datos.numero_cuenta,
        cuenta_id=cuenta.id if cuenta else None,
        importe=datos.importe,
        moneda=datos.moneda,
        request_hash=request_hash,
        fecha_local=fecha,
    )
    if motivo:
        aut.estado, aut.motivo_rechazo = "RECHAZADO", motivo
    else:
        cuenta.saldo -= datos.importe
        movimiento(db, cuenta, "DEBITO", datos.importe, "AUTORIZACION_CAJERO", operacion_id)
        sumar_consumo(db, consumo, cuenta.id, fecha, datos.importe)
        aut.estado = "AUTORIZADO"

    db.add(aut)
    evento(db, "AUTORIZACION_CAJERO", operacion_id, aut.estado, codigo=aut.motivo_rechazo, detalle=f"cajero de {banco_cajero}")
    db.flush()  # la UNIQUE (banco_cajero, operacion_id) salta acá si hubo una carrera
    return aut


# --- Cajero propio -----------------------------------------------------------------------------
def operar(db: Session, datos: SolicitudAutorizacionCajero) -> dict:
    """Retiro pedido por la interfaz del cajero de este banco, con tarjeta propia o ajena."""
    propio = get_settings().banco_id
    if datos.banco_cuenta == propio:
        aut = autorizar_retiro(db, propio, datos)
        return _salida(aut.operacion_id, aut.estado, aut.motivo_rechazo, aut.fecha_hora)

    banco = banco_registrado(db, datos.banco_cuenta)
    exigir_clave_privada()
    operacion_id = str(datos.operacion_id)
    retiro = _buscar_retiro(db, operacion_id, datos)
    if retiro is not None:
        return _salida_retiro(retiro)

    retiro = RetiroCajero(
        operacion_id=operacion_id,
        banco_cuenta=datos.banco_cuenta,
        numero_cuenta=datos.numero_cuenta,
        importe=datos.importe,
        estado="ENVIADO",
    )
    try:
        db.add(retiro)
        evento(db, "RETIRO_CAJERO", operacion_id, "ENVIADO", detalle=f"tarjeta de {datos.banco_cuenta}")
        db.commit()
    except IntegrityError:
        db.rollback()
        previo = _buscar_retiro(db, operacion_id, datos)
        if previo is None:
            raise
        return _salida_retiro(previo)

    cuerpo = {
        "operacion_id": operacion_id,
        "banco_cuenta": datos.banco_cuenta,
        "numero_cuenta": datos.numero_cuenta,
        "pin": datos.pin,
        "importe": datos.importe,
        "moneda": "PYG",
    }
    resultado = _interpretar_autorizacion(remoto.llamar(banco, "POST", "/cajero/autorizaciones", cuerpo, operacion_id))
    if resultado is None:
        resultado = _consultar_emisor(db, retiro, aceptar_no_encontrado=False)
    return _salida_retiro(_resolver_retiro(db, retiro.id, resultado))


def consultar_operacion(db: Session, operacion_id: str) -> dict:
    """Estado de una operación del cajero propio. Si quedó sin resolver, consulta al emisor."""
    retiro = db.scalar(select(RetiroCajero).where(RetiroCajero.operacion_id == operacion_id))
    if retiro is not None:
        if retiro.estado not in RESUELTOS:
            retiro = reconciliar_retiro(db, retiro.id)
        return _salida_retiro(retiro)
    aut = db.scalar(
        select(AutorizacionCajero).where(
            AutorizacionCajero.banco_cajero == get_settings().banco_id,
            AutorizacionCajero.operacion_id == operacion_id,
        )
    )
    if aut is None:
        raise ApiError("NO_ENCONTRADO", "No existe una operación de cajero con ese operacion_id")
    return _salida(aut.operacion_id, aut.estado, aut.motivo_rechazo, aut.fecha_hora)


def reconciliar_retiro(db: Session, retiro_id: int) -> RetiroCajero:
    retiro = db.get(RetiroCajero, retiro_id)
    if retiro.estado in RESUELTOS:
        return retiro
    # Pasado un minuto, una solicitud que el emisor no registró ya no puede llegar: es seguro
    # darla por rechazada. Antes de eso podría estar todavía en viaje.
    viejo = retiro.creado_en < _ahora() - timedelta(seconds=60)
    return _resolver_retiro(db, retiro.id, _consultar_emisor(db, retiro, aceptar_no_encontrado=viejo))


def retiros_para_reconciliar(db: Session) -> list[int]:
    limite = _ahora() - timedelta(seconds=60)
    return list(
        db.scalars(
            select(RetiroCajero.id).where(
                (RetiroCajero.estado == "PENDIENTE")
                | ((RetiroCajero.estado == "ENVIADO") & (RetiroCajero.actualizado_en < limite))
            )
        )
    )


def validar_pin(db: Session, numero_cuenta: str, pin: str) -> PinValidarOut:
    """Habilita el menú del cajero para una tarjeta PROPIA sin debitar nada.

    Para tarjetas de otro banco no existe ni puede existir: el contrato no tiene forma de
    validar un PIN sin autorizar y debitar en el mismo paso.
    """
    cuenta = db.scalar(select(Cuenta).where(Cuenta.numero_cuenta == numero_cuenta))
    if cuenta is None:
        return PinValidarOut(valido=False, motivo_rechazo="CUENTA_NO_EXISTE")
    if not cuenta.pin_hash or not verificar_secreto(pin, cuenta.pin_hash):
        return PinValidarOut(valido=False, motivo_rechazo="PIN_INCORRECTO")
    if cuenta.estado != "ACTIVA":
        return PinValidarOut(valido=False, motivo_rechazo="CUENTA_INACTIVA")
    return PinValidarOut(valido=True)


def consultar_cuenta(db: Session, banco_cuenta: str, numero_cuenta: str) -> CuentaCajeroOut:
    propio = get_settings().banco_id
    if banco_cuenta == propio:
        cuenta = db.scalar(select(Cuenta).where(Cuenta.numero_cuenta == numero_cuenta))
        if cuenta is None:
            raise ApiError("CUENTA_NO_EXISTE", "La cuenta no existe en este banco")
        return CuentaCajeroOut(
            banco_id=propio,
            numero_cuenta=cuenta.numero_cuenta,
            titular=cuenta.titular.nombre,
            estado=cuenta.estado,
            tipo=cuenta.tipo,
            saldo=cuenta.saldo_disponible,
        )
    datos = _cuenta_remota(db, banco_cuenta, numero_cuenta)
    # El contrato no obliga a exponer el saldo de cuentas ajenas: se informa como no disponible.
    return CuentaCajeroOut(
        banco_id=datos.get("banco_id", banco_cuenta),
        numero_cuenta=datos.get("numero_cuenta", numero_cuenta),
        titular=datos.get("titular"),
        estado=datos.get("estado", "ACTIVA"),
    )


def consultar_saldo(db: Session, banco_cuenta: str, numero_cuenta: str, pin: str) -> SaldoCajeroOut:
    """Consulta de saldo del cajero propio.

    Tarjeta propia: valida en el orden de validar_pin (cuenta existe, PIN, activa) y devuelve el
    saldo disponible (saldo menos lo reservado).

    Tarjeta ajena: el contrato no tiene consulta de saldo ni forma de validar un PIN sin retirar,
    así que el PIN no se verifica ni se envía. Se pide GET /cuentas/{n} al emisor y se muestra el
    saldo solo si ese banco lo incluye; si no, queda en null ("no disponible").
    """
    propio = get_settings().banco_id
    if banco_cuenta == propio:
        cuenta = db.scalar(select(Cuenta).where(Cuenta.numero_cuenta == numero_cuenta))
        if cuenta is None:
            raise ApiError("CUENTA_NO_EXISTE", "La cuenta no existe en este banco")
        if not cuenta.pin_hash or not verificar_secreto(pin, cuenta.pin_hash):
            raise ApiError("PIN_INCORRECTO", "El PIN no es correcto")
        if cuenta.estado != "ACTIVA":
            raise ApiError("CUENTA_INACTIVA", "La cuenta está bloqueada o cerrada")
        return SaldoCajeroOut(
            banco_id=propio,
            numero_cuenta=cuenta.numero_cuenta,
            titular=cuenta.titular.nombre,
            estado=cuenta.estado,
            saldo=cuenta.saldo_disponible,
            pin_verificado=True,
        )

    datos = _cuenta_remota(db, banco_cuenta, numero_cuenta)
    saldo = datos.get("saldo")
    if not isinstance(saldo, int) or isinstance(saldo, bool) or saldo < 0:
        saldo = None
    return SaldoCajeroOut(
        banco_id=datos.get("banco_id", banco_cuenta),
        numero_cuenta=datos.get("numero_cuenta", numero_cuenta),
        titular=datos.get("titular"),
        estado=datos.get("estado", "ACTIVA"),
        saldo=saldo,
        pin_verificado=False,
    )


def _cuenta_remota(db: Session, banco_cuenta: str, numero_cuenta: str) -> dict:
    """GET /cuentas/{n} firmado al banco emisor. Devuelve el JSON de la cuenta."""
    banco = banco_registrado(db, banco_cuenta)
    if not NUMERO_REMOTO.match(numero_cuenta):
        raise ApiError("SOLICITUD_INVALIDA", "Número de cuenta inválido")
    exigir_clave_privada()
    r = remoto.llamar(banco, "GET", f"/cuentas/{numero_cuenta}")
    if r.tipo == "ERROR":
        raise ApiError(r.codigo, r.datos.get("mensaje") or "El banco emisor rechazó la consulta", r.status)
    if r.tipo != "OK":
        raise ApiError("BANCO_NO_DISPONIBLE", "No se pudo contactar al banco emisor, probá de nuevo")
    return r.datos


def _buscar_retiro(db: Session, operacion_id: str, datos: SolicitudAutorizacionCajero) -> RetiroCajero | None:
    retiro = db.scalar(select(RetiroCajero).where(RetiroCajero.operacion_id == operacion_id))
    if retiro is not None and (retiro.banco_cuenta, retiro.numero_cuenta, retiro.importe) != (
        datos.banco_cuenta,
        datos.numero_cuenta,
        datos.importe,
    ):
        raise ApiError("CONFLICTO_IDEMPOTENCIA", "Esa operacion_id ya se usó con otros datos")
    return retiro


def _interpretar_autorizacion(r: remoto.Respuesta) -> tuple[str, str | None] | None:
    if r.tipo == "OK" and r.datos.get("estado") in RESUELTOS:
        return r.datos["estado"], r.datos.get("motivo_rechazo")
    if r.tipo == "ERROR":
        return "RECHAZADO", r.codigo
    return None


def _consultar_emisor(db: Session, retiro: RetiroCajero, aceptar_no_encontrado: bool) -> tuple[str, str | None] | None:
    banco = banco_registrado(db, retiro.banco_cuenta)
    r = remoto.llamar(banco, "GET", f"/cajero/autorizaciones/{retiro.operacion_id}")
    if r.tipo == "ERROR" and r.codigo == "NO_ENCONTRADO":
        return ("RECHAZADO", "NO_ENCONTRADO") if aceptar_no_encontrado else None
    return _interpretar_autorizacion(r)


def _resolver_retiro(db: Session, retiro_id: int, resultado: tuple[str, str | None] | None) -> RetiroCajero:
    try:
        retiro = db.scalar(
            select(RetiroCajero)
            .where(RetiroCajero.id == retiro_id)
            .with_for_update()
            .execution_options(populate_existing=True)
        )
        if retiro.estado in RESUELTOS:
            db.commit()
            return retiro
        anterior = retiro.estado
        if resultado is None:
            retiro.estado = "PENDIENTE"
        else:
            retiro.estado = resultado[0]
            retiro.motivo_rechazo = codigo_catalogo(resultado[1]) if resultado[0] == "RECHAZADO" else None
            retiro.efectivo_entregado = resultado[0] == "AUTORIZADO"
        if retiro.estado != anterior:
            evento(db, "RETIRO_CAJERO", retiro.operacion_id, retiro.estado, anterior, retiro.motivo_rechazo,
                   resultado[1] if resultado and resultado[1] and not retiro.motivo_rechazo else None)
        db.commit()
        return retiro
    except BaseException:
        db.rollback()
        raise


def _salida(operacion_id: str, estado: str, motivo: str | None, fecha) -> dict:
    return {"operacion_id": operacion_id, "estado": estado, "motivo_rechazo": motivo, "fecha_hora": fecha}


def _salida_retiro(retiro: RetiroCajero) -> dict:
    # ENVIADO todavía no tiene respuesta del emisor: para la interfaz es PENDIENTE.
    estado = retiro.estado if retiro.estado in RESUELTOS else "PENDIENTE"
    return _salida(retiro.operacion_id, estado, retiro.motivo_rechazo, retiro.actualizado_en)


def _ahora() -> datetime:
    return datetime.now(timezone.utc).replace(tzinfo=None)
