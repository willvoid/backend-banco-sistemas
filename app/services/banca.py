"""Banca personal: registro, perfil, cuentas propias, alias, movimientos y destinos.

Es una extensión propia de este banco (los docs 01-03 no dicen cómo cada banco atiende a
sus clientes). El alias es local: entre bancos solo viaja banco_id + numero_cuenta.
"""

import base64
import json
import re
from datetime import datetime, timezone

from sqlalchemy import func, or_, select, text
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from app.config import get_settings
from app.errors import ApiError
from app.models import Banco, Cuenta, Titular, Usuario
from app.passwords import hash_secreto
from app.schemas import BancoOut, DestinoOut, MovimientoOut, MovimientosOut, PerfilIn, RegistroIn
from app.services import remoto
from app.services.comun import banco_registrado, exigir_clave_privada, generar_numero_cuenta

MAX_CUENTAS_POR_TITULAR = 5
NUMERO_REMOTO = re.compile(r"^[A-Za-z0-9-]{1,30}$")


# --- Registro y perfil ---------------------------------------------------------------------------
def registrar(db: Session, datos: RegistroIn) -> tuple[Usuario, Cuenta]:
    """Crea titular, usuario y su primera cuenta (saldo 0) en una transacción.

    Si el documento ya es de un titular (por ejemplo, un cliente dado de alta por el banco),
    no se permite registrarse: cualquiera con el número de C.I. se quedaría con sus cuentas.
    """
    if db.scalar(select(Titular.id).where(Titular.documento == datos.documento)) is not None:
        raise ApiError("DOCUMENTO_REGISTRADO", "Ese documento ya está registrado. Contactá al banco.")
    try:
        titular = Titular(
            nombre=datos.nombre.strip(),
            documento=datos.documento,
            email=datos.email,
            telefono=_vacio_a_none(datos.telefono),
        )
        db.add(titular)
        db.flush()
        usuario = Usuario(titular_id=titular.id, password_hash=hash_secreto(datos.password))
        cuenta = Cuenta(numero_cuenta=generar_numero_cuenta(db), titular_id=titular.id, tipo=datos.tipo_cuenta)
        db.add_all([usuario, cuenta])
        db.commit()
    except IntegrityError:
        db.rollback()
        raise ApiError("DOCUMENTO_REGISTRADO", "Ese documento ya está registrado. Contactá al banco.") from None
    return usuario, cuenta


def actualizar_perfil(db: Session, usuario: Usuario, datos: PerfilIn) -> Titular:
    """Nombre, email y teléfono. El documento es la identidad de login y no se cambia acá."""
    titular = usuario.titular
    titular.nombre = datos.nombre.strip()
    titular.email = datos.email
    titular.telefono = _vacio_a_none(datos.telefono)
    db.commit()
    return titular


def abrir_cuenta(db: Session, usuario: Usuario, tipo: str) -> Cuenta:
    total = db.scalar(select(func.count()).select_from(Cuenta).where(Cuenta.titular_id == usuario.titular_id))
    if total >= MAX_CUENTAS_POR_TITULAR:
        raise ApiError("LIMITE_CUENTAS", f"Llegaste al máximo de {MAX_CUENTAS_POR_TITULAR} cuentas")
    cuenta = Cuenta(numero_cuenta=generar_numero_cuenta(db), titular_id=usuario.titular_id, tipo=tipo)
    db.add(cuenta)
    db.commit()
    return cuenta


def cambiar_alias(db: Session, usuario: Usuario, numero_cuenta: str, alias: str) -> Cuenta:
    cuenta = cuenta_propia(db, usuario, numero_cuenta)
    cuenta.alias = alias
    try:
        db.commit()
    except IntegrityError:
        db.rollback()
        raise ApiError("ALIAS_EN_USO", "Ese alias ya está en uso") from None
    return cuenta


def cuenta_propia(db: Session, usuario: Usuario, numero_cuenta: str) -> Cuenta:
    cuenta = db.scalar(
        select(Cuenta).where(Cuenta.numero_cuenta == numero_cuenta, Cuenta.titular_id == usuario.titular_id)
    )
    if cuenta is None:
        # Mismo error si no existe o es de otro: no se delata qué cuentas existen.
        raise ApiError("CUENTA_NO_EXISTE", "La cuenta no existe o no te pertenece")
    return cuenta


# --- Bancos y destinos -----------------------------------------------------------------------------
def listar_bancos(db: Session) -> list[BancoOut]:
    """Este banco primero y después el resto del registro, ordenado por banco_id."""
    propio = get_settings().banco_id
    bancos = db.scalars(select(Banco).where(Banco.activo.is_(True)).order_by(Banco.banco_id)).all()
    salida = [BancoOut(banco_id=b.banco_id, nombre=b.nombre) for b in bancos]
    salida.sort(key=lambda b: b.banco_id != propio)
    if not any(b.banco_id == propio for b in salida):
        salida.insert(0, BancoOut(banco_id=propio, nombre=propio))
    return salida


def resolver_destino(db: Session, banco_id: str, identificador: str) -> DestinoOut:
    """A quién se le está por transferir, antes de confirmar. Solo lectura."""
    identificador = identificador.strip()
    propio = get_settings().banco_id
    if banco_id == propio:
        cuenta = db.scalar(
            select(Cuenta).where(or_(Cuenta.numero_cuenta == identificador, Cuenta.alias == identificador.lower()))
        )
        if cuenta is None:
            raise ApiError("CUENTA_NO_EXISTE", "No existe una cuenta con ese número o alias en este banco")
        return DestinoOut(
            banco=propio, numero_cuenta=cuenta.numero_cuenta, titular=cuenta.titular.nombre, activa=cuenta.estado == "ACTIVA"
        )

    # En otro banco el alias no existe para nosotros: tiene que ser un número de cuenta.
    if not NUMERO_REMOTO.match(identificador):
        raise ApiError("SOLICITUD_INVALIDA", "Para otro banco hay que indicar el número de cuenta")
    banco = banco_registrado(db, banco_id)
    exigir_clave_privada()
    r = remoto.llamar(banco, "GET", f"/cuentas/{identificador}")
    if r.tipo == "ERROR":
        raise ApiError(r.codigo, r.datos.get("mensaje") or "El banco destino rechazó la consulta", r.status)
    if r.tipo != "OK":
        raise ApiError("BANCO_NO_DISPONIBLE", "No se pudo contactar al banco destino, probá de nuevo")
    return DestinoOut(
        banco=banco_id,
        numero_cuenta=r.datos.get("numero_cuenta", identificador),
        titular=r.datos.get("titular"),
        activa=r.datos.get("estado") == "ACTIVA",
    )


# --- Movimientos ------------------------------------------------------------------------------------
# Historial armado desde las tablas de operaciones (no hace falta una tabla nueva):
#   - transferencias que salieron de la cuenta, en cualquier estado (es información de la
#     propia cuenta, como una compra rechazada);
#   - transferencias internas y créditos interbancarios que ENTRARON, solo si se completaron
#     (un crédito rechazado no es plata que haya entrado);
#   - retiros de cajero sobre la cuenta, en cualquier estado.
# Paginación por cursor (fecha, orden): no se desordena si entra una operación nueva.
_SQL_MOVIMIENTOS = """
SELECT * FROM (
  SELECT t.transfer_id AS id,
         IF(t.tipo = 'INTERNA', 'TRANSFERENCIA_INTERNA', 'TRANSFERENCIA_INTERBANCARIA') AS tipo,
         'SALIENTE' AS direccion, t.importe, t.estado, t.motivo_rechazo,
         t.banco_destino AS banco_contraparte, t.cuenta_destino AS cuenta_contraparte,
         t.concepto, t.creado_en AS fecha_hora, CONCAT('S', LPAD(t.id, 20, '0')) AS orden
    FROM transferencias t
   WHERE t.cuenta_origen_id = :cid
  UNION ALL
  SELECT t.transfer_id, 'TRANSFERENCIA_INTERNA', 'ENTRANTE', t.importe, t.estado, NULL,
         :banco, co.numero_cuenta, t.concepto, t.creado_en, CONCAT('E', LPAD(t.id, 20, '0'))
    FROM transferencias t JOIN cuentas co ON co.id = t.cuenta_origen_id
   WHERE t.cuenta_destino_id = :cid AND t.tipo = 'INTERNA' AND t.estado = 'COMPLETADA'
  UNION ALL
  SELECT c.transfer_id, 'CREDITO_INTERBANCARIO', 'ENTRANTE', c.importe, 'COMPLETADA', NULL,
         c.banco_origen, c.cuenta_origen, c.concepto, c.fecha_hora, CONCAT('C', LPAD(c.id, 20, '0'))
    FROM creditos_interbancarios c
   WHERE c.cuenta_destino_id = :cid AND c.estado = 'ACREDITADO'
  UNION ALL
  SELECT a.operacion_id, 'RETIRO_CAJERO', 'SALIENTE', a.importe,
         IF(a.estado = 'AUTORIZADO', 'COMPLETADA', 'RECHAZADA'), a.motivo_rechazo,
         a.banco_cajero, NULL, NULL, a.fecha_hora, CONCAT('A', LPAD(a.id, 20, '0'))
    FROM autorizaciones_cajero a
   WHERE a.cuenta_id = :cid
) m
WHERE (:tipo IS NULL OR m.tipo = :tipo)
  AND (:desde IS NULL OR m.fecha_hora >= :desde)
  AND (:hasta IS NULL OR m.fecha_hora <= :hasta)
  AND (:cf IS NULL OR m.fecha_hora < :cf OR (m.fecha_hora = :cf AND m.orden < :co))
ORDER BY m.fecha_hora DESC, m.orden DESC
LIMIT :lim
"""


def listar_movimientos(
    db: Session,
    usuario: Usuario,
    numero_cuenta: str,
    tipo: str | None,
    desde: datetime | None,
    hasta: datetime | None,
    limite: int,
    cursor: str | None,
) -> MovimientosOut:
    cuenta = cuenta_propia(db, usuario, numero_cuenta)
    cf = co = None
    if cursor:
        try:
            c = json.loads(base64.urlsafe_b64decode(cursor + "=" * (-len(cursor) % 4)))
            cf, co = datetime.fromisoformat(c["f"]), str(c["o"])
        except (ValueError, KeyError, TypeError):
            raise ApiError("SOLICITUD_INVALIDA", "cursor inválido") from None

    filas = db.execute(
        text(_SQL_MOVIMIENTOS),
        {
            "cid": cuenta.id,
            "banco": get_settings().banco_id,
            "tipo": tipo,
            "desde": _utc(desde),
            "hasta": _utc(hasta),
            "cf": cf,
            "co": co,
            "lim": limite + 1,  # uno de más para saber si hay página siguiente
        },
    ).mappings().all()

    siguiente = None
    if len(filas) > limite:
        filas = filas[:limite]
        ultima = filas[-1]
        crudo = json.dumps({"f": ultima["fecha_hora"].isoformat(), "o": ultima["orden"]})
        siguiente = base64.urlsafe_b64encode(crudo.encode()).decode().rstrip("=")
    movimientos = [MovimientoOut(**{k: v for k, v in f.items() if k != "orden"}) for f in filas]
    return MovimientosOut(movimientos=movimientos, siguiente_cursor=siguiente)


def _utc(d: datetime | None) -> datetime | None:
    if d is None or d.tzinfo is None:
        return d
    return d.astimezone(timezone.utc).replace(tzinfo=None)


def _vacio_a_none(valor: str | None) -> str | None:
    valor = (valor or "").strip()
    return valor or None
