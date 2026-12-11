# ZaplazTV Movies API

Backend privado (FastAPI) para un catálogo de películas **propias o con autorización de distribución**, con generador de listas M3U. No guarda videos: solo metadatos y referencias a un almacenamiento externo.

- Documentación interactiva: `/docs` (Swagger UI)
- Salud del servicio: `/health`

## Endpoints

| Método | Ruta | Acceso |
|---|---|---|
| GET | `/` | Público |
| GET | `/health` | Público |
| GET | `/api/movies` | Público (solo metadatos, sin URL de video) |
| GET | `/api/movies/search?q=&category=` | Público |
| GET | `/api/movies/{id}` | Público |
| GET | `/api/movies/{id}/play` | Clave de lectura o admin |
| GET | `/api/playlist.m3u` | Clave de lectura o admin |
| GET | `/api/admin/status` | Admin |
| GET | `/api/admin/movies` y `/{id}` | Admin |
| POST | `/api/admin/movies` | Admin |
| PUT | `/api/admin/movies/{id}` | Admin (parcial) |
| DELETE | `/api/admin/movies/{id}` | Admin |

Claves: `X-API-Key: <clave>` en cabecera. Para reproductores IPTV que no envían cabeceras, la lista M3U también acepta `?key=<VIEWER_API_KEY>`.

## Seguridad

- Dos claves separadas: `ADMIN_API_KEY` (administrar) y `VIEWER_API_KEY` (solo leer lista/reproducir). Si se filtra la URL de la lista, no se pierde el control del catálogo.
- Sin claves configuradas, los endpoints privados responden 503 (cerrado por defecto). Mínimo 24 caracteres.
- El catálogo público nunca incluye `stream_url`.
- Al agregar una película debes enviar `rights_confirmed: true`.
- Con almacenamiento S3 se usa `s3://bucket/ruta/video.mp4` y la API genera **URLs firmadas temporales**; solo firma el bucket configurado en `S3_BUCKET`. Las credenciales nunca se devuelven.
- Las URLs `https://` se entregan tal cual: usa solo URLs que estés autorizado a compartir.
- La lista M3U se limpia (sin saltos de línea ni comillas) para evitar inyección.
- Uvicorn corre con `--no-access-log` para que `?key=` no quede en los logs de la app. Trata cualquier URL con `?key=` como secreta y rota la clave si se filtra.
- Las URLs firmadas caducan (`S3_URL_TTL_SECONDS`): el reproductor debe volver a descargar la lista para renovarlas.

## Variables de entorno

Ver `.env.example`. Mínimo para producción: `ADMIN_API_KEY`, `VIEWER_API_KEY`, `DATABASE_URL`.

## Guía paso a paso (solo Android)

Consejo: si alguna página se ve incómoda, en Chrome abre el menú ⋮ y activa **Sitio para computadoras**.

### 1. Crear el repositorio en GitHub
1. Entra a github.com e inicia sesión (o crea cuenta).
2. Toca **+** → **New repository**.
3. Nombre: `zaplaztv-movies-api`. Elige **Private**. Crea con **Create repository**.

### 2. Subir los archivos
1. En el repositorio vacío toca **uploading an existing file**.
2. Elige `main.py`, `requirements.txt`, `Procfile`, `railway.json` y `README.md` desde tu almacenamiento. Toca **Commit changes**.
3. Los archivos que empiezan con punto suelen estar ocultos en el selector de Android. Créalos a mano: **Add file → Create new file**, escribe el nombre exacto (`.gitignore`), pega el contenido y pulsa **Commit changes**. Repite con `.env.example`.

> Nunca subas un archivo `.env` con claves reales.

### 3. Conectar GitHub con Railway
1. Entra a railway.com → **Login with GitHub**.
2. **New Project → Deploy from GitHub repo** → autoriza el acceso → elige `zaplaztv-movies-api`.
3. Railway detecta Python y despliega. El primer intento puede fallar o arrancar sin claves: es normal hasta el paso 4.

> Revisa los precios y créditos actuales en railway.com; este proyecto está pensado para consumir poco.

### 4. Variables de entorno y base de datos
1. En el proyecto: **+ New → Database → Add PostgreSQL**.
2. Abre tu servicio web → pestaña **Variables** y agrega:
   - `DATABASE_URL` = `${{Postgres.DATABASE_URL}}` (ajusta "Postgres" si tu base tiene otro nombre).
   - `ADMIN_API_KEY` = `${{ secret(40) }}` (Railway genera un valor aleatorio). Si prefieres, escribe tú 32+ caracteres aleatorios.
   - `VIEWER_API_KEY` = `${{ secret(40) }}` (otro valor distinto).
3. Lee los valores generados en la pestaña Variables y **guárdalos en un gestor de contraseñas**.
4. Opcional (almacenamiento S3, p. ej. Cloudflare R2 o Backblaze B2): `S3_ENDPOINT_URL`, `S3_BUCKET`, `S3_ACCESS_KEY_ID`, `S3_SECRET_ACCESS_KEY`, `S3_REGION`. Mantén el bucket **privado**.

### 5. Desplegar
1. Al guardar variables Railway redepliega. Si no, en **Deployments** usa **Redeploy**.
2. Ve a **Settings → Networking → Generate Domain** para obtener tu URL pública.

### 6. Comprobar que funciona
1. Abre `https://TU-DOMINIO/health` → debe mostrar `{"status":"ok","database":"ok"}`.
2. Abre `https://TU-DOMINIO/docs` → toca **Authorize**, pega tu `ADMIN_API_KEY` en `APIKeyHeader`.
3. Prueba `GET /api/admin/status`. Debe responder 200. Con clave incorrecta, 401.

### 7. Generar una lista M3U de prueba
Usa solo contenido propio, de dominio público o con licencia que permita distribuirlo (por ejemplo, las películas abiertas de la Blender Foundation; confirma la licencia en su sitio oficial). Sube el archivo a tu almacenamiento y usa su ruta real.

1. En `/docs` → `POST /api/admin/movies` → **Try it out** con este cuerpo (reemplaza los marcadores):

```json
{
  "name": "NOMBRE DE TU VIDEO AUTORIZADO",
  "description": "Contenido de prueba autorizado",
  "year": 2024,
  "category": "Pruebas",
  "duration_minutes": 10,
  "cover_url": "https://TU-DOMINIO-AUTORIZADO/portada.jpg",
  "stream_url": "s3://TU-BUCKET/ruta/archivo.mp4",
  "rights_confirmed": true,
  "active": true
}
```

   `stream_url` puede ser `s3://...` (URL temporal firmada) o una URL `https://` autorizada. `cover_url` es opcional.
2. Comprueba `GET /api/movies` y `GET /api/movies/search?q=nombre`.
3. En el navegador abre `https://TU-DOMINIO/api/playlist.m3u?key=TU_VIEWER_API_KEY&download=false` para ver el texto, o sin `download=false` para descargar `zaplaztv-movies.m3u`.
4. Resultado esperado:

```
#EXTM3U
#EXTINF:600 tvg-id="..." tvg-name="..." tvg-logo="..." group-title="Pruebas",...
https://...(URL firmada o autorizada)
```

5. En un reproductor IPTV (p. ej. el que uses en Android) agrega la lista por URL con la dirección del paso 3.

Si una película es `s3://` y falta la configuración S3, se omite de la lista (cabecera `X-Skipped-Entries` indica cuántas).

## Producción y costos

- **SQLite es solo para desarrollo**: en Railway el disco no es persistente. Usa PostgreSQL.
- Los videos viven en el almacenamiento externo, no en Railway. Compara precios de salida de datos (egress) del proveedor antes de elegir.
- El servicio es ligero: un solo archivo, sin cola de tareas ni workers.

## Desarrollo local (opcional)

```
pip install -r requirements.txt
ADMIN_API_KEY=una-clave-de-al-menos-24-caracteres uvicorn main:app --reload
```
