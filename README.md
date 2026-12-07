```text
  _   _ ______ _______ _____          _____ _    _ ______
 | \ | |  ____|__   __/ ____|   /\   / ____| |  | |  ____|
 |  \| | |__     | | | |       /  \ | |    | |__| | |__
 | . ` |  __|    | | | |      / /\ \| |    |  __  |  __|
 | |\  | |____   | | | |____ / ____ \ |____| |  | | |____
 |_| \_|______|  |_|  \_____/_/    \_\_____|_|  |_|______|

```

# Jellyfin NetCache

**A self-hosted, persistent byte-range caching reverse proxy for Jellyfin.**

Jellyfin NetCache is a three-container Docker Compose deployment designed to offload repeated Direct Play video traffic from a limited home upload connection onto a high-bandwidth VPS.

Your media library stays exactly where it is. NetCache intelligently caches media slices on your VPS, allowing subsequent playback requests to be served locally without repeatedly pulling the same data from your home server.

---

## ARCHITECTURE

NetCache consists of three services working together.

### 1. NGINX - Reverse Proxy & Cache

**Image:** `nginx:1.27-alpine`

NGINX transparently serves Jellyfin over HTTP using `LISTEN_PORT` (default: `8080`).

Features:

- **Byte-range slicing:** Splits Direct Play video streams (`/Videos/{id}/stream` with `static=true` or `Static=true`) into aligned byte-range slices. Default: `2m`.
- **Persistent HDD cache:** Stores media slices using `CACHE_MAX_SIZE` (default: `900g`) and `CACHE_INACTIVE` (default: `90d`).
- **SSD asset cache:** Stores posters and web UI assets separately on SSD.
- **Automatic eviction:** Uses NGINX's native asynchronous LRU cache manager.
- **Per-slice eviction:** Individual slices are evicted rather than entire movies.
- **Cache key normalization:** Normalizes client UUID formats, including hyphenated versus non-hyphenated IDs, uppercase/lowercase, and `.mkv` / `.mp4` extensions.
- **Version-aware caching:** Uses Jellyfin's authoritative `MediaSourceId` and `ETag` to prevent stale or mismatched media from being served.

Cache keys use the following structure:

```text
dp|<canonical_item_id>|<media_source_id>|<etag>|<slice_range>
```

NGINX writes sanitized telemetry to:

```text
/var/log/nginx/jellyfin-cache.log
```

No query strings, API keys, or authentication tokens are written to this log.

**Storage note:** Cache eviction operates asynchronously. Leave at least 10% free space on the cache mount.

### 2. AUTH-GATE - Authentication & Authorization

An internal-only Python service listening on port `8097`.

Before NGINX serves every cached Direct Play slice, it invokes `auth-gate` through `auth_request`.

Features:

- **Authenticated identity:** Never trusts client-supplied `UserId`. Instead, resolves the authenticated user through Jellyfin's `/Users/Me` endpoint.
- **Library permissions:** Enforces per-user library and parental restrictions through `/Users/{id}/Items/{itemId}`.
- **Media source validation:** Rejects unknown client-supplied `MediaSourceId` values with HTTP `403`, preventing cache-key pollution.
- **Authoritative metadata:** Returns `X-JF-Item-Id`, `X-JF-Media-Source`, and `X-JF-Cache-Version` headers.
- **Authorization caching:** Caches authorization results for five minutes per token, item, and media source.

### 3. PREWARMER - Automated Cache Warming

A Python service using `ffprobe` to proactively populate the media cache.

The prewarmer runs a daily, non-persistent UTC scheduler controlled by `PREWARM_SCHEDULE_UTC` (default: `08:00`).

Features:

- **Dynamic library discovery:** Discovers movies from configured `INCLUDE_LIBRARIES` through Jellyfin's `/Library/VirtualFolders` endpoint.
- **Precise VBR positioning:** Uses `ffprobe` through an ephemeral loopback forwarder to locate the exact byte offset at `PREWARM_MINUTES` (default: `20` minutes).
- **Container metadata coverage:** Also warms the final two slices (the last 4 MiB) of each file so MKV Cues and MP4 container indexes are cached.
- **Persistent probe database:** Stores probe results in SQLite.
- **Existing cache detection:** Skips slices already verified on disk.
- **Shared cache path:** Warms missing slices through `http://nginx:80`, ensuring playback and prewarming use the exact same cache.
- **Upload protection:** Enforces `RATE_MBPS`, `MAX_GIB`, `MAX_MINUTES`, and `MIN_FREE_GIB` guardrails.
- **Playback awareness:** Automatically pauses whenever active Jellyfin playback is detected through `/Sessions`.

---

## IMPORTANT CAVEATS

### Direct Play Only

NetCache intentionally caches Direct Play streams only (`static=true` or `Static=true`).

The following requests bypass the cache by design and return `X-Cache-Status: BYPASS`:

- Transcoded HLS streams (`/hls1/...`).
- Non-static progressive streams.
- Browser MKV remuxes.

This prevents incompatible client profiles from receiving the wrong media representation.

### Remote Bitrate Limits

Jellyfin's `RemoteClientBitrateLimit` can prevent NetCache from being used.

For example, if your Jellyfin server enforces an 8 Mbps remote bitrate limit, a movie with a higher source bitrate will be forced into HLS transcoding and will not hit the Direct Play cache.

Native clients such as Jellyfin Media Player, Android TV, Apple TV, Infuse, and Swiftfin can Direct Play within the allowed bitrate and benefit from the VPS cache.

### Changing SLICE_SIZE

**Do not change `SLICE_SIZE` on an existing populated cache without clearing it first.**

Slices cached under a different size will not match new requests.

### Log Growth & Rotation

The `nginx:1.27-alpine` container does not include `logrotate` by default.

Periodically rotate or truncate:

```text
/var/log/nginx/jellyfin-cache.log
```

After rotating the log, instruct NGINX to reopen its log files:

```bash
docker compose exec nginx nginx -s reopen
```

The `jf-cache-status` utility automatically reads rotated `.1` and `.gz` logs.

---

## QUICKSTART

### 1. Obtain the Repository

Clone or extract this repository on your VPS and navigate into the project directory.

### 2. Create Your Environment File

```bash
cp .env.example .env
chmod 600 .env
```

Edit `.env` with your Jellyfin connection details, API key, storage paths, and library names.

### 3. Configure Jellyfin Connectivity

**JELLYFIN_ORIGIN_URL**

This is the address NetCache uses to reach your Jellyfin server.

Examples:

- Tailscale / WireGuard IP:
  `http://100.64.0.10:8096`

- Direct VPN / LAN IP:
  `http://192.168.1.50:8096`

- Local reverse tunnel (Linux):
  `http://host.docker.internal:8096`

IMPORTANT - REVERSE TUNNELS:

If using Rathole, frp, SSH, or a similar local reverse tunnel, it must bind to the Docker bridge IP or `0.0.0.0` protected by your host firewall.

Binding only to `127.0.0.1` will cause containers to receive `Connection refused`.

**JELLYFIN_API_KEY**

Generate an API key from:

Jellyfin Dashboard -> API Keys

Add the generated key to your `.env` file.

**CACHE_HDD_PATH / CACHE_SSD_PATH**

Point these variables to your VPS storage mounts.

Example:

```dotenv
CACHE_HDD_PATH=/mnt/hdd-cache
CACHE_SSD_PATH=/var/cache/jellyfin-ssd
```

**INCLUDE_LIBRARIES**

Specify the exact, comma-separated names of your Jellyfin movie libraries.

Example:

```dotenv
INCLUDE_LIBRARIES=Movies,4K Movies
```

### 4. Build and Start NetCache

```bash
docker compose up -d --build
```

### 5. Verify Deployment

Check container status:

```bash
docker compose ps
```

Run a prewarmer dry-run to verify library discovery and cache coverage:

```bash
docker compose exec prewarmer jf-prewarm --dry-run
```

Review cache status and per-movie coverage:

```bash
docker compose exec prewarmer jf-cache-status --movies
```

---

## TLS & REVERSE PROXY CONFIGURATION

The NGINX container listens on plain HTTP through `LISTEN_PORT` (default: `8080`).

Terminate TLS in front of NetCache using one of the following configurations.

### OPTION A: CADDY (AUTOMATIC HTTPS)

Add the following to your Caddyfile:

```caddyfile
jellyfin.example.com {
    reverse_proxy 127.0.0.1:8080 {
        flush_interval -1
    }
}
```

Caddy automatically handles HTTPS certificate provisioning and renewal.

### OPTION B: NGINX PROXY MANAGER / HOST NGINX

Forward:

```text
https://jellyfin.example.com
              |
              v
http://127.0.0.1:8080
```

Ensure the outer reverse proxy has the following configured:

- WebSockets support enabled (required for `/socket`).
- `proxy_buffering off;` so byte ranges stream directly from the inner cache.
- `proxy_read_timeout 86400s;` on `/socket`.
- `proxy_send_timeout 86400s;` on `/socket`.

The extended WebSocket timeouts prevent the outer proxy from dropping idle connections every 60 seconds.

### OPTION C: CLOUDFLARE TUNNEL (CLOUDFLARED)

Configure your public hostname's service URL to:

```text
http://127.0.0.1:8080
```

NOTE:

Ensure your usage complies with Cloudflare's Terms of Service regarding video streaming.

---

## COMMON COMMANDS

### Cache Status

View cache health, storage usage, recent prewarm runs, and 24-hour HIT/MISS statistics:

```bash
docker compose exec prewarmer jf-cache-status
```

Include the per-movie 20-minute prewarm coverage table:

```bash
docker compose exec prewarmer jf-cache-status --movies
```

Skip the full HDD/SSD directory scan for faster output:

```bash
docker compose exec prewarmer jf-cache-status --fast
```

### JSON Output

Generate machine-readable JSON with a custom lookback window:

```bash
docker compose exec prewarmer jf-cache-status --hours 48 --json
```

### Cache Prewarming

Run a dry-run to probe the catalog and report missing slices without downloading:

```bash
docker compose exec prewarmer jf-prewarm --dry-run
```

Manually trigger a live prewarm run. This still honors `.env` guardrails and the single-instance lock:

```bash
docker compose exec prewarmer jf-prewarm
```

### NGINX Logs

Follow sanitized cache telemetry in real time:

```bash
docker compose exec nginx tail -f /var/log/nginx/jellyfin-cache.log
```

---

## LICENSE

MIT License
