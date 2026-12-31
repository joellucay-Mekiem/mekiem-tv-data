# Mekiem TV Data

Repositorio público de **configuración remota, listas legales verificadas y metadatos de actualización** para la app Android **Mekiem TV** (`cl.mekiem.tv`).

## Archivos principales

- `version.json` — Última versión publicada en GitHub Releases (`versionCode`, `versionName`, `apkUrl`, `sha256`, `changelog`). La app lo consulta al presionar **Actualizar app**.
- `sources_config.json` — Fuentes IPTV públicas y legales que la app consulta al presionar **Actualizar canales**, permitiendo cambiar URLs o prioridades sin recompilar la APK.
- `canales_probados.m3u` — Lista curada generada automáticamente por GitHub Actions (`check_m3u_ci.py`). Elimina enlaces muertos (`404`, `timeout`, respuestas no-HLS) pero **conserva señales `GEO` / `403`** porque los servidores de GitHub corren fuera de Chile.
- `status.json` — Resumen de la última verificación automática (fecha UTC, contadores por estado y por fuente).
- `.github/workflows/check_lists.yml` — Workflow automático que corre cada 12 horas (y manualmente desde la pestaña *Actions*).

## Nota legal y de seguridad

- Este repositorio **no aloja video**, ni listas piratas, ni *keystores* ni credenciales.
- Solo indexa enlaces públicos y gratuitos de proyectos comunitarios abiertos (`Free-TV/IPTV`, `iptv-org` bajo `Unlicense`, `Alplox/json-teles`).
- Las APKs firmadas se publican únicamente en **GitHub Releases**, verificadas por SHA-256 desde la app.
