# vigilante-media

Servicio HTTP minimo para resolver y servir frames de evidencia ya almacenados por
`vigilante-ingestion`.

Slice 1 no crea catalogo ni tablas. Resuelve on-demand referencias `s3://bucket/key`,
`minio://bucket/key` y, para compatibilidad local, paths bajo roots configuradas.
El `media_id` es deterministico a partir de la referencia canonica y permite usar
`GET /api/v1/media/{media_id}` y `GET /api/v1/media/{media_id}/content` sin que
el frontend conozca buckets ni credenciales.

## Endpoints

- `GET /health`
- `GET /api/v1/media/resolve?ref=s3://vigilante-frames/frames/cam01/frame.jpg`
- `GET /api/v1/media/{media_id}`
- `GET /api/v1/media/{media_id}/content`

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
- `PUBLIC_BASE_URL=http://127.0.0.1:8030`

No se exponen secretos S3/MinIO al cliente. El endpoint `/content` abre el objeto
desde el servicio y devuelve el binario con `Content-Type` y `Content-Length`
cuando estan disponibles.

## Arranque local

```bash
python3.11 -m venv .venv
source .venv/bin/activate
pip install -r requirements.txt
uvicorn app.main:app --reload --host 127.0.0.1 --port 8030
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
python -m app.main --max-frames 1 --publish-mode jsonl
```

Resolver un frame:

```bash
cd ../vigilante-media
source .venv/bin/activate
uvicorn app.main:app --host 127.0.0.1 --port 8030
curl "http://127.0.0.1:8030/api/v1/media/resolve?ref=s3://vigilante-frames/<object_key>"
```

Luego abrir el `content_url` devuelto o consultar:

```bash
curl -o frame.jpg "http://127.0.0.1:8030/api/v1/media/<media_id>/content"
```

## Pruebas

```bash
pytest
```

Las pruebas cubren parseo de referencias S3, `media_id` estable, resolucion S3
con cliente fake, errores de referencia y objeto faltante, endpoints `/resolve`
y `/content`, y compatibilidad con path local bajo roots configuradas.
