"""ZaplazTV Movies API
Catálogo privado de películas propias o con autorización de distribución.
No almacena archivos de video: solo metadatos y referencias a un almacenamiento externo.
"""

import logging
import os
import re
import secrets
import uuid
from collections.abc import Iterator
from contextlib import asynccontextmanager
from datetime import datetime, timezone
from functools import lru_cache
from urllib.parse import unquote, urlparse

from dotenv import load_dotenv
from fastapi import Depends, FastAPI, HTTPException, Query, Response
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import JSONResponse
from fastapi.security import APIKeyHeader, APIKeyQuery
from pydantic import BaseModel, ConfigDict, Field, field_validator
from sqlalchemy import (
    Boolean,
    DateTime,
    Integer,
    String,
    Text,
    create_engine,
    func,
    select,
    text,
)
from sqlalchemy.orm import DeclarativeBase, Mapped, Session, mapped_column, sessionmaker

load_dotenv()

APP_NAME = "ZaplazTV Movies API"
APP_VERSION = "1.0.0"

logger = logging.getLogger("zaplaztv")
logging.basicConfig(level=logging.INFO)


# --------------------------------------------------------------------------
# Configuración (todo viene de variables de entorno; nada de secretos en código)
# --------------------------------------------------------------------------
def _env(name: str, default: str = "") -> str:
    return os.getenv(name, default).strip()


MIN_KEY_LENGTH = 24


def _load_key(name: str) -> str:
    value = _env(name)
    if value and len(value) < MIN_KEY_LENGTH:
        logger.warning("%s es demasiado corta (mínimo %d caracteres): se ignora.", name, MIN_KEY_LENGTH)
        return ""
    return value


ADMIN_API_KEY = _load_key("ADMIN_API_KEY")
VIEWER_API_KEY = _load_key("VIEWER_API_KEY")

S3_ENDPOINT_URL = _env("S3_ENDPOINT_URL")
S3_BUCKET = _env("S3_BUCKET")
S3_ACCESS_KEY_ID = _env("S3_ACCESS_KEY_ID")
S3_SECRET_ACCESS_KEY = _env("S3_SECRET_ACCESS_KEY")
S3_REGION = _env("S3_REGION", "auto")
try:
    S3_URL_TTL_SECONDS = max(60, min(int(_env("S3_URL_TTL_SECONDS", "21600")), 604800))
except ValueError:
    S3_URL_TTL_SECONDS = 21600

CORS_ORIGINS = [o.strip() for o in _env("CORS_ORIGINS").split(",") if o.strip()]


def _normalize_db_url(url: str) -> str:
    if not url:
        return "sqlite:///./zaplaztv.db"  # solo desarrollo
    if url.startswith("postgres://"):
        url = "postgresql://" + url[len("postgres://"):]
    if url.startswith("postgresql://"):
        url = "postgresql+psycopg://" + url[len("postgresql://"):]
    return url


DATABASE_URL = _normalize_db_url(_env("DATABASE_URL"))
IS_SQLITE = DATABASE_URL.startswith("sqlite")

engine = create_engine(
    DATABASE_URL,
    connect_args={"check_same_thread": False} if IS_SQLITE else {},
    pool_pre_ping=not IS_SQLITE,
)
SessionLocal = sessionmaker(bind=engine, autoflush=False, expire_on_commit=False)


# --------------------------------------------------------------------------
# Modelo de base de datos
# --------------------------------------------------------------------------
def _utcnow() -> datetime:
    return datetime.now(timezone.utc)


class Base(DeclarativeBase):
    pass


class Movie(Base):
    __tablename__ = "movies"

    id: Mapped[str] = mapped_column(String(32), primary_key=True, default=lambda: uuid.uuid4().hex)
    name: Mapped[str] = mapped_column(String(200), index=True)
    description: Mapped[str | None] = mapped_column(Text, nullable=True)
    year: Mapped[int | None] = mapped_column(Integer, nullable=True)
    category: Mapped[str] = mapped_column(String(80), index=True)
    duration_minutes: Mapped[int | None] = mapped_column(Integer, nullable=True)
    cover_url: Mapped[str | None] = mapped_column(String(2048), nullable=True)
    # https://... (URL autorizada) o s3://bucket/ruta/archivo.mp4 (se firma al vuelo)
    stream_url: Mapped[str] = mapped_column(String(2048))
    rights_confirmed: Mapped[bool] = mapped_column(Boolean, default=False)
    active: Mapped[bool] = mapped_column(Boolean, default=True, index=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=_utcnow)
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=_utcnow, onupdate=_utcnow)


def get_db() -> Iterator[Session]:
    db = SessionLocal()
    try:
        yield db
    finally:
        db.close()


# --------------------------------------------------------------------------
# Esquemas y validación
# --------------------------------------------------------------------------
_CONTROL = re.compile(r"[\x00-\x1f\x7f]")
_WHITESPACE_OR_CONTROL = re.compile(r"[\s\x00-\x1f\x7f]")


def _clean_line(value: str) -> str:
    return " ".join(_CONTROL.sub(" ", value).split())


def _check_url(value: str, allow_s3: bool) -> str:
    value = value.strip()
    if _WHITESPACE_OR_CONTROL.search(value):
        raise ValueError("La URL no puede contener espacios ni saltos de línea.")
    parsed = urlparse(value)
    if parsed.scheme == "https" and parsed.netloc:
        return value
    if allow_s3 and parsed.scheme == "s3" and parsed.netloc and parsed.path.strip("/"):
        return value
    allowed = "https://... o s3://bucket/ruta/archivo" if allow_s3 else "https://..."
    raise ValueError(f"URL inválida. Formato permitido: {allowed}")


class MovieBase(BaseModel):
    model_config = ConfigDict(str_strip_whitespace=True)

    name: str = Field(..., min_length=1, max_length=200, examples=["Mi película de ejemplo"])
    description: str | None = Field(None, max_length=2000)
    year: int | None = Field(None, ge=1888, le=2100)
    category: str = Field(..., min_length=1, max_length=80, examples=["Documental"])
    duration_minutes: int | None = Field(None, ge=1, le=1000)
    cover_url: str | None = Field(None, max_length=2048, description="URL https de la portada.")
    stream_url: str = Field(
        ...,
        max_length=2048,
        description="URL https autorizada o s3://bucket/ruta/archivo.mp4 (se firma temporalmente).",
    )

    @field_validator("name", "category")
    @classmethod
    def _line(cls, v: str) -> str:
        v = _clean_line(v)
        if not v:
            raise ValueError("No puede estar vacío.")
        return v

    @field_validator("cover_url")
    @classmethod
    def _cover(cls, v: str | None) -> str | None:
        if v is None or v.strip() == "":
            return None
        return _check_url(v, allow_s3=False)

    @field_validator("stream_url")
    @classmethod
    def _stream(cls, v: str) -> str:
        return _check_url(v, allow_s3=True)


class MovieCreate(MovieBase):
    rights_confirmed: bool = Field(
        ...,
        description="Debe ser true: confirmas que tienes derechos o autorización para distribuir este contenido.",
    )
    active: bool = True

    @field_validator("rights_confirmed")
    @classmethod
    def _rights(cls, v: bool) -> bool:
        if v is not True:
            raise ValueError("Debes confirmar que tienes derechos de distribución (rights_confirmed=true).")
        return v


class MovieUpdate(BaseModel):
    """Actualización parcial: solo se modifican los campos enviados."""

    model_config = ConfigDict(str_strip_whitespace=True)

    name: str | None = Field(None, min_length=1, max_length=200)
    description: str | None = Field(None, max_length=2000)
    year: int | None = Field(None, ge=1888, le=2100)
    category: str | None = Field(None, min_length=1, max_length=80)
    duration_minutes: int | None = Field(None, ge=1, le=1000)
    cover_url: str | None = Field(None, max_length=2048)
    stream_url: str | None = Field(None, max_length=2048)
    active: bool | None = None

    @field_validator("name", "category")
    @classmethod
    def _line(cls, v: str | None) -> str:
        if v is None:
            raise ValueError("No puede ser null.")
        v = _clean_line(v)
        if not v:
            raise ValueError("No puede estar vacío.")
        return v

    @field_validator("cover_url")
    @classmethod
    def _cover(cls, v: str | None) -> str | None:
        if v is None or v.strip() == "":
            return None
        return _check_url(v, allow_s3=False)

    @field_validator("stream_url")
    @classmethod
    def _stream(cls, v: str | None) -> str:
        if v is None:
            raise ValueError("No puede ser null.")
        return _check_url(v, allow_s3=True)

    @field_validator("active")
    @classmethod
    def _active(cls, v: bool | None) -> bool:
        if v is None:
            raise ValueError("No puede ser null.")
        return v


class MovieOut(BaseModel):
    """Vista pública: NO incluye la URL de reproducción."""

    model_config = ConfigDict(from_attributes=True)

    id: str
    name: str
    description: str | None
    year: int | None
    category: str
    duration_minutes: int | None
    cover_url: str | None


class MovieAdminOut(MovieOut):
    stream_url: str
    rights_confirmed: bool
    active: bool
    created_at: datetime
    updated_at: datetime


class PlayOut(BaseModel):
    id: str
    name: str
    play_url: str
    expires_in_seconds: int | None = Field(
        None, description="Segundos de validez de la URL; null si es una URL fija https."
    )


# --------------------------------------------------------------------------
# Seguridad: API Keys
# --------------------------------------------------------------------------
_header_key = APIKeyHeader(name="X-API-Key", auto_error=False, description="API Key en cabecera.")
_query_key = APIKeyQuery(
    name="key",
    auto_error=False,
    description="API Key de lectura (para reproductores IPTV que no envían cabeceras).",
)


def _match(provided: str | None, expected: str) -> bool:
    if not provided or not expected:
        return False
    return secrets.compare_digest(provided.encode("utf-8"), expected.encode("utf-8"))


def require_admin(header_key: str | None = Depends(_header_key)) -> None:
    if not ADMIN_API_KEY:
        raise HTTPException(503, "El servidor no tiene ADMIN_API_KEY configurada (mínimo 24 caracteres).")
    if not _match(header_key, ADMIN_API_KEY):
        raise HTTPException(401, "API Key inválida o ausente.", headers={"WWW-Authenticate": "ApiKey"})


def require_viewer(
    header_key: str | None = Depends(_header_key),
    query_key: str | None = Depends(_query_key),
) -> None:
    """Acepta la clave de lectura (VIEWER_API_KEY) o la de administración."""
    if not ADMIN_API_KEY and not VIEWER_API_KEY:
        raise HTTPException(503, "El servidor no tiene claves de acceso configuradas.")
    provided = header_key or query_key
    if not (_match(provided, VIEWER_API_KEY) or _match(provided, ADMIN_API_KEY)):
        raise HTTPException(401, "API Key inválida o ausente.", headers={"WWW-Authenticate": "ApiKey"})


# --------------------------------------------------------------------------
# Almacenamiento externo (compatible con S3: Cloudflare R2, Backblaze B2, AWS S3...)
# --------------------------------------------------------------------------
class PlaybackUnavailable(Exception):
    pass


def s3_configured() -> bool:
    return bool(S3_BUCKET and S3_ACCESS_KEY_ID and S3_SECRET_ACCESS_KEY)


@lru_cache(maxsize=1)
def _s3_client():
    import boto3
    from botocore.config import Config

    return boto3.client(
        "s3",
        endpoint_url=S3_ENDPOINT_URL or None,
        aws_access_key_id=S3_ACCESS_KEY_ID,
        aws_secret_access_key=S3_SECRET_ACCESS_KEY,
        region_name=S3_REGION or "auto",
        config=Config(signature_version="s3v4", s3={"addressing_style": "path"}),
    )


def resolve_playback_url(stream_url: str) -> tuple[str, int | None]:
    """Devuelve (url_reproducible, segundos_de_validez).
    - https://...  -> se entrega tal cual (debe ser una URL que tú estés autorizado a compartir).
    - s3://bucket/key -> se genera una URL firmada temporal. Solo se firma el bucket configurado.
    """
    parsed = urlparse(stream_url)
    if parsed.scheme == "https":
        return stream_url, None
    if parsed.scheme == "s3":
        if not s3_configured():
            raise PlaybackUnavailable("Almacenamiento S3 no configurado en el servidor.")
        if parsed.netloc != S3_BUCKET:
            raise PlaybackUnavailable("El bucket de la URL no coincide con el bucket permitido.")
        key = unquote(parsed.path.lstrip("/"))
        try:
            url = _s3_client().generate_presigned_url(
                "get_object",
                Params={"Bucket": S3_BUCKET, "Key": key},
                ExpiresIn=S3_URL_TTL_SECONDS,
            )
        except Exception:  # noqa: BLE001
            logger.exception("No se pudo firmar la URL del almacenamiento.")
            raise PlaybackUnavailable("No se pudo generar la URL temporal.")
        return url, S3_URL_TTL_SECONDS
    raise PlaybackUnavailable("Tipo de URL no soportado.")


# --------------------------------------------------------------------------
# Utilidades
# --------------------------------------------------------------------------
def _like(term: str) -> str:
    escaped = term.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")
    return f"%{escaped}%"


def _filtered(q: str | None, category: str | None, only_active: bool):
    stmt = select(Movie)
    if only_active:
        stmt = stmt.where(Movie.active.is_(True))
    if q:
        stmt = stmt.where(Movie.name.ilike(_like(q.strip()), escape="\\"))
    if category:
        stmt = stmt.where(func.lower(Movie.category) == category.strip().lower())
    return stmt


def _m3u_text(value: str | None) -> str:
    """Limpia texto para M3U: sin saltos de línea ni comillas dobles (evita inyección de líneas)."""
    if not value:
        return ""
    return _clean_line(value).replace('"', "'")


def _get_active_or_404(db: Session, movie_id: str) -> Movie:
    movie = db.get(Movie, movie_id)
    if not movie or not movie.active:
        raise HTTPException(404, "Película no encontrada.")
    return movie


def _get_or_404(db: Session, movie_id: str) -> Movie:
    movie = db.get(Movie, movie_id)
    if not movie:
        raise HTTPException(404, "Película no encontrada.")
    return movie


# --------------------------------------------------------------------------
# Aplicación
# --------------------------------------------------------------------------
@asynccontextmanager
async def lifespan(_: FastAPI):
    Base.metadata.create_all(engine)
    if not ADMIN_API_KEY:
        logger.warning("ADMIN_API_KEY no configurada: los endpoints /api/admin responderán 503.")
    if IS_SQLITE:
        logger.warning("Usando SQLite: válido para desarrollo, NO persistente en Railway. Configura DATABASE_URL.")
    yield


DESCRIPTION = """
Backend privado de catálogo y reproducción para **contenido propio o con autorización de distribución**.

**Autenticación**
- Endpoints `/api/admin/*`: cabecera `X-API-Key` con la `ADMIN_API_KEY`.
- `/api/playlist.m3u` y `/api/movies/{id}/play`: `X-API-Key` o `?key=` con la `VIEWER_API_KEY` (o la de admin).
- Catálogo público (`/api/movies`, búsqueda): solo metadatos, nunca URLs de reproducción.

Usa el botón **Authorize** para probar desde Swagger.
"""

app = FastAPI(
    title=APP_NAME,
    version=APP_VERSION,
    description=DESCRIPTION,
    lifespan=lifespan,
)

if CORS_ORIGINS:
    app.add_middleware(
        CORSMiddleware,
        allow_origins=CORS_ORIGINS,
        allow_methods=["GET", "POST", "PUT", "DELETE"],
        allow_headers=["X-API-Key", "Content-Type"],
    )


# ----------------------------- Públicos ------------------------------------
@app.get("/", tags=["Sistema"], summary="Información del servicio")
def root():
    return {"name": APP_NAME, "version": APP_VERSION, "docs": "/docs", "health": "/health"}


@app.get("/health", tags=["Sistema"], summary="Estado del servicio")
def health(db: Session = Depends(get_db)):
    try:
        db.execute(text("SELECT 1"))
    except Exception:  # noqa: BLE001
        logger.exception("Fallo en la comprobación de base de datos.")
        return JSONResponse(status_code=503, content={"status": "error", "database": "error"})
    return {"status": "ok", "database": "ok"}


@app.get("/api/movies", response_model=list[MovieOut], tags=["Catálogo"], summary="Listar películas activas")
def list_movies(
    category: str | None = Query(None, max_length=80),
    limit: int = Query(50, ge=1, le=200),
    offset: int = Query(0, ge=0),
    db: Session = Depends(get_db),
):
    stmt = _filtered(None, category, only_active=True).order_by(Movie.name).limit(limit).offset(offset)
    return db.scalars(stmt).all()


# IMPORTANTE: /search debe declararse ANTES de /{movie_id}
@app.get("/api/movies/search", response_model=list[MovieOut], tags=["Catálogo"], summary="Buscar por nombre y/o categoría")
def search_movies(
    q: str | None = Query(None, max_length=200, description="Texto a buscar en el nombre."),
    category: str | None = Query(None, max_length=80),
    limit: int = Query(50, ge=1, le=200),
    offset: int = Query(0, ge=0),
    db: Session = Depends(get_db),
):
    stmt = _filtered(q, category, only_active=True).order_by(Movie.name).limit(limit).offset(offset)
    return db.scalars(stmt).all()


@app.get("/api/movies/{movie_id}", response_model=MovieOut, tags=["Catálogo"], summary="Detalle de una película")
def get_movie(movie_id: str, db: Session = Depends(get_db)):
    return _get_active_or_404(db, movie_id)


# ----------------------- Con clave de lectura ------------------------------
@app.get(
    "/api/movies/{movie_id}/play",
    response_model=PlayOut,
    tags=["Reproducción"],
    summary="Obtener URL de reproducción (requiere API Key)",
    dependencies=[Depends(require_viewer)],
)
def play_movie(movie_id: str, response: Response, db: Session = Depends(get_db)):
    movie = _get_active_or_404(db, movie_id)
    try:
        url, ttl = resolve_playback_url(movie.stream_url)
    except PlaybackUnavailable as exc:
        raise HTTPException(503, str(exc))
    response.headers["Cache-Control"] = "no-store"
    return PlayOut(id=movie.id, name=movie.name, play_url=url, expires_in_seconds=ttl)


@app.get(
    "/api/playlist.m3u",
    tags=["Reproducción"],
    summary="Generar lista M3U (requiere API Key)",
    dependencies=[Depends(require_viewer)],
    responses={200: {"content": {"audio/x-mpegurl": {}}}},
)
def playlist(
    category: str | None = Query(None, max_length=80, description="Filtrar por categoría."),
    download: bool = Query(True, description="true = descarga el archivo; false = muestra el texto en el navegador."),
    db: Session = Depends(get_db),
):
    movies = db.scalars(_filtered(None, category, only_active=True).order_by(Movie.category, Movie.name)).all()

    lines = ["#EXTM3U"]
    skipped = 0
    for movie in movies:
        try:
            url, _ = resolve_playback_url(movie.stream_url)
        except PlaybackUnavailable:
            skipped += 1
            continue
        duration = movie.duration_minutes * 60 if movie.duration_minutes else -1
        name = _m3u_text(movie.name)
        logo = _m3u_text(movie.cover_url)
        group = _m3u_text(movie.category)
        lines.append(
            f'#EXTINF:{duration} tvg-id="{movie.id}" tvg-name="{name}" '
            f'tvg-logo="{logo}" group-title="{group}",{name}'
        )
        lines.append(url)

    headers = {"Cache-Control": "no-store", "X-Skipped-Entries": str(skipped)}
    if download:
        headers["Content-Disposition"] = 'attachment; filename="zaplaztv-movies.m3u"'
        media_type = "audio/x-mpegurl"
    else:
        media_type = "text/plain; charset=utf-8"
    return Response(content="\n".join(lines) + "\n", media_type=media_type, headers=headers)


# --------------------------- Administración --------------------------------
@app.get(
    "/api/admin/status",
    tags=["Administración"],
    summary="Estado detallado del sistema",
    dependencies=[Depends(require_admin)],
)
def admin_status(db: Session = Depends(get_db)):
    total = db.scalar(select(func.count()).select_from(Movie)) or 0
    active = db.scalar(select(func.count()).select_from(Movie).where(Movie.active.is_(True))) or 0
    return {
        "name": APP_NAME,
        "version": APP_VERSION,
        "database": "sqlite (desarrollo)" if IS_SQLITE else "postgresql",
        "movies_total": total,
        "movies_active": active,
        "viewer_key_configured": bool(VIEWER_API_KEY),
        "storage_s3_configured": s3_configured(),
        "signed_url_ttl_seconds": S3_URL_TTL_SECONDS,
    }


@app.get(
    "/api/admin/movies",
    response_model=list[MovieAdminOut],
    tags=["Administración"],
    summary="Listar todas las películas (incluye inactivas)",
    dependencies=[Depends(require_admin)],
)
def admin_list_movies(
    q: str | None = Query(None, max_length=200),
    category: str | None = Query(None, max_length=80),
    limit: int = Query(50, ge=1, le=200),
    offset: int = Query(0, ge=0),
    db: Session = Depends(get_db),
):
    stmt = _filtered(q, category, only_active=False).order_by(Movie.created_at.desc()).limit(limit).offset(offset)
    return db.scalars(stmt).all()


@app.get(
    "/api/admin/movies/{movie_id}",
    response_model=MovieAdminOut,
    tags=["Administración"],
    summary="Consultar una película (admin)",
    dependencies=[Depends(require_admin)],
)
def admin_get_movie(movie_id: str, db: Session = Depends(get_db)):
    return _get_or_404(db, movie_id)


@app.post(
    "/api/admin/movies",
    response_model=MovieAdminOut,
    status_code=201,
    tags=["Administración"],
    summary="Agregar película",
    dependencies=[Depends(require_admin)],
)
def create_movie(payload: MovieCreate, db: Session = Depends(get_db)):
    movie = Movie(**payload.model_dump())
    db.add(movie)
    db.commit()
    db.refresh(movie)
    return movie


@app.put(
    "/api/admin/movies/{movie_id}",
    response_model=MovieAdminOut,
    tags=["Administración"],
    summary="Editar película (actualización parcial)",
    dependencies=[Depends(require_admin)],
)
def update_movie(movie_id: str, payload: MovieUpdate, db: Session = Depends(get_db)):
    movie = _get_or_404(db, movie_id)
    for field, value in payload.model_dump(exclude_unset=True).items():
        setattr(movie, field, value)
    db.commit()
    db.refresh(movie)
    return movie


@app.delete(
    "/api/admin/movies/{movie_id}",
    status_code=204,
    tags=["Administración"],
    summary="Eliminar película",
    dependencies=[Depends(require_admin)],
)
def delete_movie(movie_id: str, db: Session = Depends(get_db)):
    movie = _get_or_404(db, movie_id)
    db.delete(movie)
    db.commit()
    return Response(status_code=204)
