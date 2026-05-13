# vigilante-media

Servicio HTTP minimo para resolver y servir frames de evidencia ya almacenados por
`vigilante-ingestion`.

Slice 1 no crea catalogo ni tablas. Resuelve on-demand referencias `s3://bucket/key`,
`minio://bucket/key` y, para compatibilidad local, paths bajo roots configuradas.
El `media_id` es deterministico a partir de la referencia canonica y permite usar
`GET /api/v1/media/{media_id}` y `GET /api/v1/media/{media_id}/content` sin que
el frontend conozca buckets ni credenciales.

Slice 2 agrega soporte de **thumbnails on-demand** para imágenes, con cache local
en disco y sin tablas nuevas.

Slice 3 agrega **clips cortos derivados** desde secuencias de frames ya
almacenados. No requiere video continuo original: busca frames vecinos de la
misma cámara/directorio temporal, genera un MP4 bajo demanda con `ffmpeg` y lo
cachea localmente.

## Endpoints

- `GET /health`
- `GET /api/v1/media/resolve?ref=s3://vigilante-frames/frames/cam01/frame.jpg`
- `GET /api/v1/media/{media_id}`
- `GET /api/v1/media/{media_id}/content`
- `GET /api/v1/media/{media_id}/thumbnail`  ← **nuevo en slice 2**
- `GET /api/v1/media/{media_id}/clip`
- `GET /api/v1/media/{media_id}/clip/content`

La respuesta de metadata incluye:

- `media_id`
- `bucket`
- `object_key`
- `content_type`
- `size_bytes`
- `captured_at`
- `last_modified_at`
- `camera_id`
- `checksum_sha256` si existe en metadata
- `etag`
- `metadata` del JSON lateral si existe
- `content_url`
- `thumbnail_url` ← URL al endpoint de thumbnail (solo para imágenes)
- `thumbnail_content_type` ← `image/jpeg` para el derivado servido
- `thumbnail_width` / `thumbnail_height` ← dimensiones esperadas cuando el metadata de origen las permite inferir
- `thumbnail_available` ← `true` si el asset es una imagen compatible
- `thumbnail_status` ← `available` o `unsupported`
- `clip_available`, `clip_status`, `clip_url`
- `clip_content_type`, `clip_duration_seconds`, `clip_frame_count`, `clip_fps`
- `clip_width` / `clip_height`

## Thumbnails

El endpoint `/thumbnail` genera un JPEG de ancho máximo configurable (default 320px)
de forma on-demand usando Pillow. `/resolve` y `/media/{media_id}` exponen la URL
y metadata del derivado; el binario se crea recién cuando alguien pide el
thumbnail:

1. Primera solicitud: descarga la imagen original → redimensiona → guarda en
   `thumbnail_cache/{media_id}.jpg` → sirve el resultado.
2. Solicitudes siguientes: sirve directamente desde cache (sin re-procesar).

**Sin MinIO adicional, sin tablas, sin batch jobs.**

Respuestas HTTP del endpoint thumbnail:

| Código | Causa |
|--------|-------|
| 200    | Thumbnail generado o servido desde cache |
| 404    | media_id no existe |
| 413    | Imagen original > límite configurado |
| 415    | Asset no es una imagen |
| 422    | Error de decodificación de imagen |

## Clips derivados

`/clip` evalúa si el frame base tiene contexto suficiente y devuelve metadata
sin codificar video todavía. `/clip/content` genera el MP4 en la primera
solicitud y lo guarda en `clip_cache/{media_id}.mp4`; después sirve el archivo
cacheado.

Estrategia inicial de vecindad:

- misma cámara cuando `camera_id` está disponible;
- mismo directorio temporal del objeto (`frames/{camera_id}/YYYY/MM/DD/...`);
- orden por `captured_at` del sidecar y fallback al timestamp del nombre;
- ventana configurable de frames antes/después;
- filtro de cercanía temporal con `MEDIA_CLIP_MAX_NEIGHBOR_GAP_SECONDS`;
- preferencia por el mismo `source_uri` si el metadata lo permite.

Fallos como frames insuficientes, storage inaccesible o `ffmpeg` ausente
devuelven `clip_available=false` y un `clip_status` explicativo sin romper
`content_url` ni `thumbnail_url`.

## Configuracion

```bash
cp .env.example .env
```

Variables principales:

- `STORAGE_S3_ENDPOINT=localhost:9000`
- `STORAGE_S3_ACCESS_KEY=minio`
- `STORAGE_S3_SECRET_KEY=minio123`
- `STORAGE_S3_SECURE=false`
- `MEDIA_LOCAL_ROOTS=storage,../vigilante-ingestion/storage`
- `PUBLIC_BASE_URL=http://127.0.0.1:8110`
- `LOG_LEVEL=INFO`
- `RUNTIME_LOG_LEVEL_PATH=.runtime/log-level`
- `RUNTIME_LOG_LEVEL_POLL_SECONDS=2.0`

Variables de thumbnail (Slice 2):

- `MEDIA_THUMBNAIL_CACHE_DIR=thumbnail_cache` — Directorio de cache en disco
- `MEDIA_THUMBNAIL_MAX_WIDTH=320` — Ancho máximo del thumbnail en píxeles
- `MEDIA_THUMBNAIL_MAX_SOURCE_BYTES=20971520` — Límite de bytes de imagen fuente (20 MB)

Variables de clip derivado (Slice 3):

- `MEDIA_CLIP_CACHE_DIR=clip_cache` — Directorio de cache local de MP4 derivados
- `MEDIA_CLIP_FRAMES_BEFORE=3` y `MEDIA_CLIP_FRAMES_AFTER=3` — Ventana simple de frames
- `MEDIA_CLIP_MIN_FRAME_COUNT=2` — Mínimo para declarar clip disponible
- `MEDIA_CLIP_FPS=2` — FPS del clip derivado
- `MEDIA_CLIP_MAX_NEIGHBOR_GAP_SECONDS=15` — Filtro de cercanía temporal
- `MEDIA_CLIP_MAX_SOURCE_BYTES=20971520` — Límite por frame fuente
- `MEDIA_CLIP_FFMPEG_BIN=ffmpeg` — Binario usado para codificar MP4

No se exponen secretos S3/MinIO al cliente. El endpoint `/content` abre el objeto
desde el servicio y devuelve el binario con `Content-Type` y `Content-Length`
cuando estan disponibles.

## Logging operativo

`INFO` registra resolución de media, apertura de contenido y generación de
thumbnail/clip con `media_id` y campos cortos. Referencias completas, paths,
metadata y object keys largos quedan en `DEBUG`.

Para cambiar nivel sin reiniciar:

```bash
printf 'DEBUG\n' > .runtime/log-level
printf 'INFO\n' > .runtime/log-level
```

## Arranque local

```bash
python3.11 -m venv .venv
source .venv/bin/activate
pip install -r requirements.txt
uvicorn app.main:app --reload --host 127.0.0.1 --port 8110
```

## Validacion local con MinIO

Levantar soporte:

```bash
docker compose -f ../vigilante-docs/docker/docker-compose.support.yml up -d minio
```

Generar frames reales con ingestion hacia MinIO:

```bash
cd ../vigilante-ingestion
python3.11 -m venv .venv
source .venv/bin/activate
pip install -r requirements.txt
INGESTION_STORAGE_BACKEND=minio \
INGESTION_MINIO_ENDPOINT=localhost:9000 \
INGESTION_MINIO_ACCESS_KEY=minio \
INGESTION_MINIO_SECRET_KEY=minio123 \
INGESTION_MINIO_BUCKET=vigilante-frames \
python -m app.main --max-frames 5 --publish-mode jsonl
```

Resolver un frame y obtener thumbnail:

```bash
cd ../vigilante-media
source .venv/bin/activate
uvicorn app.main:app --host 127.0.0.1 --port 8110

# Resolver metadata (incluye thumbnail_url)
curl "http://127.0.0.1:8110/api/v1/media/resolve?ref=s3://vigilante-frames/<object_key>"

# Obtener thumbnail (JPEG 320px)
curl -o thumbnail.jpg "http://127.0.0.1:8110/api/v1/media/<media_id>/thumbnail"

# Obtener imagen original completa
curl -o frame.jpg "http://127.0.0.1:8110/api/v1/media/<media_id>/content"

# Consultar metadata de clip
curl "http://127.0.0.1:8110/api/v1/media/<media_id>/clip"

# Generar/servir clip MP4 derivado
curl -o clip.mp4 "http://127.0.0.1:8110/api/v1/media/<media_id>/clip/content"
```

## Pruebas

```bash
pytest
```

Las pruebas cubren parseo de referencias S3, `media_id` estable, resolucion S3
con cliente fake, errores de referencia y objeto faltante, endpoints `/resolve`,
`/content` y `/thumbnail`, thumbnail on-demand con Pillow, cache en segunda llamada,
compatibilidad con path local bajo roots configuradas, assets no-imagen, vecindad
de frames, metadata de clip, cache/generacion de clip, fallback cuando faltan
frames o `ffmpeg`, y endpoints `/clip` y `/clip/content`.
