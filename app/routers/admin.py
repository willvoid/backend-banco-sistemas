from fastapi import APIRouter, Depends
from sqlalchemy.orm import Session

from app.database import get_db
from app.dependencies import requerir_clave_admin
from app.schemas import CuentaAdminOut, CuentaNuevaAdminIn, EstadoIn, PinIn
from app.services import admin

# Back office del banco, protegido con X-Admin-Key (si no está configurada, responde 503).
router = APIRouter(prefix="/admin", tags=["Back office (X-Admin-Key)"], dependencies=[Depends(requerir_clave_admin)])


@router.post("/cuentas", response_model=CuentaAdminOut, status_code=201)
def crear_cuenta(datos: CuentaNuevaAdminIn, db: Session = Depends(get_db)):
    """Alta de una cuenta. Si el documento no existe, también crea el titular."""
    return admin.crear_cuenta(db, datos)


@router.get("/cuentas/{numero_cuenta}", response_model=CuentaAdminOut)
def obtener_cuenta(numero_cuenta: str, db: Session = Depends(get_db)):
    return admin.salida(admin.obtener(db, numero_cuenta))


@router.patch("/cuentas/{numero_cuenta}/estado", response_model=CuentaAdminOut)
def cambiar_estado(numero_cuenta: str, datos: EstadoIn, db: Session = Depends(get_db)):
    """ACTIVA, BLOQUEADA o CERRADA (doc 01, sección 3)."""
    return admin.cambiar_estado(db, numero_cuenta, datos.estado)


@router.patch("/cuentas/{numero_cuenta}/pin", response_model=CuentaAdminOut)
def cambiar_pin(numero_cuenta: str, datos: PinIn, db: Session = Depends(get_db)):
    """PIN de 4 dígitos para operar en cajeros. Se guarda solo el hash."""
    return admin.cambiar_pin(db, numero_cuenta, datos.pin)
