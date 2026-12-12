import hashlib
import ipaddress
import json
import os
import shutil
import sqlite3
import time
import uuid
from datetime import datetime, timezone
from urllib import request as urlrequest
from urllib.parse import quote

from flask import Flask, abort, jsonify, request, send_from_directory
from markupsafe import escape
from werkzeug.utils import safe_join

app = Flask(__name__)
UPLOAD_FOLDER = os.environ.get("UPLOAD_FOLDER", "uploads")
os.makedirs(UPLOAD_FOLDER, exist_ok=True)

# ---------------------------------------------------------------------------
# Estatísticas de visualização
#
# Cada acesso a /view/<filename> é registrado num banco SQLite (stats.db),
# criado automaticamente ao lado deste arquivo. O IP não é guardado em
# texto claro: só um hash dele, suficiente para contar visitantes únicos.
# ---------------------------------------------------------------------------

BASE_DIR = os.path.dirname(os.path.abspath(__file__))
DB_PATH = os.environ.get("STATS_DB", os.path.join(BASE_DIR, "stats.db"))
STATS_TOKEN = os.environ.get("STATS_TOKEN", "")
GEO_TIMEOUT = 2  # segundos para a consulta de geolocalização


def _get_db():
    conn = sqlite3.connect(DB_PATH, timeout=30)
    conn.row_factory = sqlite3.Row
    # WAL + timeout generoso: o gunicorn roda vários workers e o SQLite
    # precisa tolerar escritas concorrentes sem "database is locked".
    conn.execute("PRAGMA journal_mode=WAL")
    conn.execute("PRAGMA busy_timeout=30000")
    conn.execute("PRAGMA synchronous=NORMAL")
    conn.executescript(
        """
        CREATE TABLE IF NOT EXISTS views (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            viewed_at TEXT NOT NULL,
            filename TEXT NOT NULL,
            ip_hash TEXT NOT NULL,
            user_agent TEXT NOT NULL DEFAULT '',
            referrer TEXT NOT NULL DEFAULT '',
            country TEXT NOT NULL DEFAULT 'desconhecido',
            city TEXT NOT NULL DEFAULT 'desconhecido'
        );
        CREATE INDEX IF NOT EXISTS idx_views_filename ON views(filename);
        CREATE INDEX IF NOT EXISTS idx_views_viewed_at ON views(viewed_at);
        CREATE TABLE IF NOT EXISTS geo_cache (
            ip_hash TEXT PRIMARY KEY,
            country TEXT NOT NULL,
            city TEXT NOT NULL,
            cached_at TEXT NOT NULL
        );
        CREATE TABLE IF NOT EXISTS city_geo (
            city TEXT NOT NULL,
            country TEXT NOT NULL,
            lat REAL,
            lng REAL,
            PRIMARY KEY (city, country)
        );
        """
    )
    # Migração: coordenadas para o mapa de calor (bancos antigos não têm).
    for table in ("views", "geo_cache"):
        cols = {r[1] for r in conn.execute("PRAGMA table_info(%s)" % table)}
        if "lat" not in cols:
            conn.execute("ALTER TABLE %s ADD COLUMN lat REAL" % table)
            conn.execute("ALTER TABLE %s ADD COLUMN lng REAL" % table)
    conn.commit()
    return conn


def _client_ip():
    if request.access_route:
        return request.access_route[0]
    return request.remote_addr or ""


def _is_public_ip(ip):
    try:
        return ipaddress.ip_address(ip).is_global
    except ValueError:
        return False


def _geo_lookup(ip, ip_hash):
    # País/cidade/coordenadas por IP (best-effort, com cache).
    # Nunca levanta exceção. Coordenadas são em nível de cidade.
    if not _is_public_ip(ip):
        return ("Local", "Local", None, None)
    conn = None
    try:
        conn = _get_db()
        row = conn.execute(
            "SELECT country, city, lat, lng FROM geo_cache WHERE ip_hash = ?",
            (ip_hash,),
        ).fetchone()
        if row and row["lat"] is not None:
            return (row["country"], row["city"], row["lat"], row["lng"])
        country, city, lat, lng = "desconhecido", "desconhecido", None, None
        try:
            req = urlrequest.Request(
                "http://ip-api.com/json/%s?fields=status,country,city,lat,lon" % ip,
                headers={"User-Agent": "meu-host-html/1.0"},
            )
            with urlrequest.urlopen(req, timeout=GEO_TIMEOUT) as resp:
                data = json.loads(resp.read().decode("utf-8", "replace"))
            if data.get("status") == "success":
                country = data.get("country") or "desconhecido"
                city = data.get("city") or "desconhecido"
                lat = data.get("lat")
                lng = data.get("lon")
        except Exception:
            pass
        try:
            conn.execute(
                "INSERT OR REPLACE INTO geo_cache"
                " (ip_hash, country, city, cached_at, lat, lng)"
                " VALUES (?, ?, ?, ?, ?, ?)",
                (
                    ip_hash,
                    country,
                    city,
                    datetime.now(timezone.utc).isoformat(),
                    lat,
                    lng,
                ),
            )
            conn.commit()
        except Exception:
            pass
        return (country, city, lat, lng)
    except Exception:
        return ("desconhecido", "desconhecido", None, None)
    finally:
        if conn is not None:
            conn.close()


def log_view(filename):
    # Registra um acesso a /view/<filename>. Nunca quebra a resposta.
    try:
        ip = _client_ip()
        ip_hash = hashlib.sha256(ip.encode("utf-8")).hexdigest()[:16]
        country, city, lat, lng = _geo_lookup(ip, ip_hash)
        conn = _get_db()
        try:
            conn.execute(
                "INSERT INTO views (viewed_at, filename, ip_hash, user_agent,"
                " referrer, country, city, lat, lng)"
                " VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
                (
                    datetime.now(timezone.utc).isoformat(),
                    filename,
                    ip_hash,
                    (request.headers.get("User-Agent") or "")[:500],
                    (request.referrer or "")[:500],
                    country,
                    city,
                    lat,
                    lng,
                ),
            )
            conn.commit()
        finally:
            conn.close()
    except Exception:
        pass


@app.route("/")
def index():
    return '''
    <!DOCTYPE html>
    <html>
    <head>
        <title>Meu HTML Host</title>
        <meta name="viewport" content="width=device-width, initial-scale=1">
        <style>
            body { font-family: Arial, sans-serif; margin: 20px; text-align: center; background: #f4f4f9;}
            .container { max-width: 600px; margin: auto; padding: 30px; background: white; border-radius: 10px; box-shadow: 0 4px 8px rgba(0,0,0,0.1); }
            input[type=file] { margin: 20px 0; font-size: 16px; }
            button { padding: 12px 24px; background-color: #5C5CFF; color: white; border: none; cursor: pointer; border-radius: 5px; font-size: 16px; font-weight: bold;}
            button:hover { background-color: #4b4be6; }
            #result { margin-top: 20px; font-size: 18px; word-break: break-all; }
            a { color: #5C5CFF; text-decoration: none; }
            a:hover { text-decoration: underline; }
        </style>
    </head>
    <body>
        <div class="container">
            <h2>☁️ Hospedagem Rápida de HTML</h2>
            <p>Selecione um arquivo .html para gerar um link público.</p>
            <form id="uploadForm">
                <input type="file" name="file" accept=".html,.htm" required>
                <br>
                <button type="button" onclick="uploadFile()">Gerar Link</button>
            </form>
            <div id="result"></div>
        </div>
        
        <script>
            function uploadFile() {
                var btn = document.querySelector("button");
                btn.innerText = "Enviando...";
                var formData = new FormData(document.getElementById("uploadForm"));
                fetch("/upload", {
                    method: "POST",
                    body: formData
                })
                .then(response => response.json())
                .then(data => {
                    btn.innerText = "Gerar Link";
                    if(data.url) {
                        document.getElementById("result").innerHTML = "✅ Link Pronto!<br><br><a href=\\""+data.url+"\\" target=\\"_blank\\">"+data.url+"</a>";
                    } else {
                        document.getElementById("result").innerText = "❌ Erro: " + data.error;
                    }
                })
                .catch(error => {
                    btn.innerText = "Gerar Link";
                    console.error("Error:", error);
                });
            }
        </script>
    </body>
    </html>
    '''

@app.route("/upload", methods=["POST"])
def upload_file():
    if "file" not in request.files:
        return jsonify({"error": "Nenhum arquivo enviado"}), 400
    file = request.files["file"]
    if file.filename == "":
        return jsonify({"error": "Arquivo invalido"}), 400
    if file and file.filename.endswith((".html", ".htm")):
        file_id = str(uuid.uuid4())[:8]
        new_filename = f"{file_id}_{file.filename}"
        file.save(os.path.join(UPLOAD_FOLDER, new_filename))
        
        host_url = request.host_url
        if "http://" in host_url and not "localhost" in host_url and not "127.0.0.1" in host_url:
            host_url = host_url.replace("http://", "https://")
            
        url = host_url + "view/" + new_filename
        return jsonify({"url": url})
    return jsonify({"error": "Apenas arquivos HTML sao permitidos"}), 400

@app.route("/view/<filename>")
def view_file(filename):
    path = safe_join(UPLOAD_FOLDER, filename)
    if path is None or not os.path.isfile(path):
        abort(404)
    log_view(filename)
    return send_from_directory(UPLOAD_FOLDER, filename)


# ---------------------------------------------------------------------------
# Painel de estatísticas
# ---------------------------------------------------------------------------

def _classify_browser(ua):
    low = (ua or "").lower()
    if any(t in low for t in ("bot", "crawler", "spider", "curl", "wget", "python-requests", "headless")):
        return "Robô"
    if "edg/" in low:
        return "Edge"
    if "opr/" in low or "opera" in low:
        return "Opera"
    if "chrome/" in low:
        return "Chrome"
    if "firefox/" in low:
        return "Firefox"
    if "safari/" in low:
        return "Safari"
    return "Outro"


def _classify_device(ua):
    low = (ua or "").lower()
    if "ipad" in low or "tablet" in low:
        return "Tablet"
    if "mobile" in low or "android" in low or "iphone" in low:
        return "Celular"
    return "Computador"


def _table(headers, rows):
    head = "".join("<th>%s</th>" % escape(h) for h in headers)
    if rows:
        body = "\n".join(
            "<tr>" + "".join("<td>%s</td>" % escape(str(c)) for c in row) + "</tr>"
            for row in rows
        )
    else:
        body = '<tr><td colspan="%d">Nenhum dado ainda.</td></tr>' % len(headers)
    return "<table><tr>%s</tr>\n%s\n</table>" % (head, body)


def _fmt_bytes(n):
    for unit in ("B", "KB", "MB", "GB"):
        if n < 1024:
            return "%.1f %s" % (n, unit) if unit != "B" else "%d B" % n
        n /= 1024.0
    return "%.1f TB" % n


def _storage_info():
    # Uso de disco do volume (banco + uploads), para o painel /stats.
    info = {}
    try:
        usage = shutil.disk_usage(os.path.dirname(os.path.abspath(DB_PATH)))
        info["disk_total"] = usage.total
        info["disk_used"] = usage.used
        info["disk_free"] = usage.free
    except Exception:
        pass
    try:
        info["db_size"] = sum(
            os.path.getsize(DB_PATH + suffix)
            for suffix in ("", "-wal", "-shm")
            if os.path.exists(DB_PATH + suffix)
        )
    except Exception:
        info["db_size"] = 0
    try:
        files = [
            os.path.join(UPLOAD_FOLDER, f)
            for f in os.listdir(UPLOAD_FOLDER)
            if os.path.isfile(os.path.join(UPLOAD_FOLDER, f))
        ]
        info["uploads_count"] = len(files)
        info["uploads_size"] = sum(os.path.getsize(f) for f in files)
    except Exception:
        info["uploads_count"] = 0
        info["uploads_size"] = 0
    return info


@app.route("/stats")
def stats():
    # Proteção opcional: defina STATS_TOKEN no ambiente para exigir
    # ?token=... na URL do painel.
    if STATS_TOKEN and request.args.get("token") != STATS_TOKEN:
        abort(403)
    token = request.args.get("token", "")
    mapa_link = "/stats/mapa" + (("?token=" + quote(token)) if token else "")
    conn = _get_db()
    try:
        total = conn.execute("SELECT COUNT(*) AS n FROM views").fetchone()["n"]
        total_uniques = conn.execute(
            "SELECT COUNT(DISTINCT ip_hash) AS n FROM views"
        ).fetchone()["n"]
        total_files = conn.execute(
            "SELECT COUNT(DISTINCT filename) AS n FROM views"
        ).fetchone()["n"]
        per_file = conn.execute(
            "SELECT filename, COUNT(*) AS views, COUNT(DISTINCT ip_hash) AS uniques,"
            " MIN(viewed_at) AS first_seen, MAX(viewed_at) AS last_seen"
            " FROM views GROUP BY filename ORDER BY views DESC"
        ).fetchall()
        per_day = conn.execute(
            "SELECT substr(viewed_at, 1, 10) AS day, COUNT(*) AS views"
            " FROM views GROUP BY day ORDER BY day DESC LIMIT 30"
        ).fetchall()
        referrers = conn.execute(
            "SELECT referrer, COUNT(*) AS views FROM views"
            " GROUP BY referrer ORDER BY views DESC LIMIT 20"
        ).fetchall()
        countries = conn.execute(
            "SELECT country, COUNT(*) AS views FROM views"
            " GROUP BY country ORDER BY views DESC LIMIT 20"
        ).fetchall()
        cities = conn.execute(
            "SELECT city, country, COUNT(*) AS views FROM views"
            " GROUP BY city, country ORDER BY views DESC LIMIT 20"
        ).fetchall()
        user_agents = [
            r["user_agent"]
            for r in conn.execute(
                "SELECT user_agent FROM views ORDER BY id DESC LIMIT 10000"
            ).fetchall()
        ]
        recent = conn.execute(
            "SELECT viewed_at, filename, country, city, user_agent, referrer"
            " FROM views ORDER BY id DESC LIMIT 50"
        ).fetchall()
    finally:
        conn.close()

    browsers = {}
    devices = {}
    for ua in user_agents:
        b = _classify_browser(ua)
        browsers[b] = browsers.get(b, 0) + 1
        d = _classify_device(ua)
        devices[d] = devices.get(d, 0) + 1

    per_file_rows = [
        (r["filename"], r["views"], r["uniques"], r["first_seen"], r["last_seen"])
        for r in per_file
    ]
    per_day_rows = [(r["day"], r["views"]) for r in per_day]
    browser_rows = sorted(browsers.items(), key=lambda kv: -kv[1])
    device_rows = sorted(devices.items(), key=lambda kv: -kv[1])
    referrer_rows = [
        (r["referrer"] or "(acesso direto)", r["views"]) for r in referrers
    ]
    country_rows = [(r["country"], r["views"]) for r in countries]
    city_rows = [
        ("%s (%s)" % (r["city"], r["country"]), r["views"]) for r in cities
    ]
    recent_rows = [
        (
            r["viewed_at"],
            r["filename"],
            "%s / %s" % (r["country"], r["city"]),
            _classify_browser(r["user_agent"]),
            _classify_device(r["user_agent"]),
            r["referrer"] or "(acesso direto)",
        )
        for r in recent
    ]

    storage = _storage_info()
    storage_rows = [
        ("Arquivos publicados", "%d (%s)" % (storage["uploads_count"], _fmt_bytes(storage["uploads_size"]))),
        ("Banco de estatísticas", _fmt_bytes(storage["db_size"])),
    ]
    if "disk_total" in storage:
        pct = 100.0 * storage["disk_used"] / storage["disk_total"] if storage["disk_total"] else 0
        storage_rows.append(
            ("Disco do volume", "%s de %s (%.1f%% usado, %s livres)" % (
                _fmt_bytes(storage["disk_used"]),
                _fmt_bytes(storage["disk_total"]),
                pct,
                _fmt_bytes(storage["disk_free"]),
            ))
        )

    css = (
        "body { font-family: Arial, sans-serif; margin: 20px; background: #f4f4f9; color: #222; }"
        " .container { max-width: 900px; margin: auto; padding: 30px; background: white; border-radius: 10px; box-shadow: 0 4px 8px rgba(0,0,0,0.1); }"
        " h1, h2 { color: #333; } a { color: #5C5CFF; text-decoration: none; }"
        " table { border-collapse: collapse; width: 100%; margin: 10px 0 25px 0; }"
        " th, td { border: 1px solid #ddd; padding: 8px; text-align: left; font-size: 14px; word-break: break-word; }"
        " th { background: #f0f0ff; } tr:nth-child(even) td { background: #fafafa; }"
        " .cards { display: flex; gap: 15px; margin: 15px 0 25px 0; flex-wrap: wrap; }"
        " .card { flex: 1; min-width: 150px; background: #f0f0ff; border-radius: 8px; padding: 15px; text-align: center; }"
        " .card b { font-size: 28px; display: block; }"
        " .muted { color: #666; font-size: 13px; }"
    )
    html = (
        "<!DOCTYPE html><html><head><title>Estatísticas — Meu HTML Host</title>"
        '<meta name="viewport" content="width=device-width, initial-scale=1">'
        "<style>" + css + "</style></head><body><div class='container'>"
        "<h1>📊 Estatísticas de visualização</h1>"
        '<p><a href="/">← Voltar para o upload</a> · <a href="' + mapa_link + '">🔥 Mapa de calor</a></p>'
        "<div class='cards'>"
        "<div class='card'><b>" + str(total) + "</b>visualizações</div>"
        "<div class='card'><b>" + str(total_uniques) + "</b>visitantes únicos</div>"
        "<div class='card'><b>" + str(total_files) + "</b>arquivos visualizados</div>"
        "</div>"
        "<h2>Por arquivo</h2>"
        + _table(
            ["Arquivo", "Views", "Únicos", "Primeira vez", "Última vez"], per_file_rows
        )
        + "<h2>Views por dia</h2>"
        + _table(["Dia (UTC)", "Views"], per_day_rows)
        + "<h2>Navegadores</h2>"
        + _table(["Navegador", "Views"], browser_rows)
        + "<h2>Aparelhos</h2>"
        + _table(["Aparelho", "Views"], device_rows)
        + "<h2>Origem (referrer)</h2>"
        + _table(["Origem", "Views"], referrer_rows)
        + "<h2>Países</h2>"
        + _table(["País", "Views"], country_rows)
        + "<h2>Cidades</h2>"
        + _table(["Cidade", "Views"], city_rows)
        + "<h2>Visualizações recentes</h2>"
        + _table(
            ["Data/hora (UTC)", "Arquivo", "País / Cidade", "Navegador", "Aparelho", "Origem"],
            recent_rows,
        )
        + "<h2>Armazenamento</h2>"
        + _table(["Item", "Uso"], storage_rows)
        + "<p class='muted'>Horários em UTC. O endereço IP não é guardado — só um hash "
        "dele, usado para contar visitantes únicos. A localização é uma estimativa "
        "pelo IP e pode aparecer como “desconhecido”.</p>"
        "</div></body></html>"
    )
    return html

# ---------------------------------------------------------------------------
# Mapa de calor das visualizações
#
# Pontos vêm das coordenadas gravadas em cada view. Views antigas (sem
# coordenadas) são localizadas pela cidade/país via Nominatim, com cache
# na tabela city_geo — assim o histórico também aparece no mapa.
# ---------------------------------------------------------------------------

def _geocode_city(conn, city, country):
    row = conn.execute(
        "SELECT lat, lng FROM city_geo WHERE city = ? AND country = ?",
        (city, country),
    ).fetchone()
    if row:
        return (row["lat"], row["lng"])
    lat = lng = None
    try:
        q = quote("%s, %s" % (city, country))
        req = urlrequest.Request(
            "https://nominatim.openstreetmap.org/search?format=json&limit=1&q=" + q,
            headers={"User-Agent": "meu-host-html/1.0 (mapa de calor de views)"},
        )
        with urlrequest.urlopen(req, timeout=5) as resp:
            data = json.loads(resp.read().decode("utf-8", "replace"))
        if data:
            lat = float(data[0]["lat"])
            lng = float(data[0]["lon"])
    except Exception:
        pass
    try:
        conn.execute(
            "INSERT OR REPLACE INTO city_geo (city, country, lat, lng)"
            " VALUES (?, ?, ?, ?)",
            (city, country, lat, lng),
        )
        conn.commit()
    except Exception:
        pass
    return (lat, lng)


@app.route("/stats/mapa")
def stats_mapa():
    if STATS_TOKEN and request.args.get("token") != STATS_TOKEN:
        abort(403)
    token = request.args.get("token", "")
    token_qs = ("?token=" + quote(token)) if token else ""
    filename = request.args.get("file", "")

    conn = _get_db()
    try:
        files = [
            r["filename"]
            for r in conn.execute(
                "SELECT filename, COUNT(*) AS n FROM views"
                " GROUP BY filename ORDER BY n DESC"
            ).fetchall()
        ]
        where = "WHERE filename = ?" if filename else ""
        params = (filename,) if filename else ()
        # Views com coordenadas: agrupa por ponto (2 casas ≈ 1 km).
        rows = conn.execute(
            "SELECT city, country, ROUND(lat, 2) AS la, ROUND(lng, 2) AS ln,"
            " COUNT(*) AS n FROM views " + where
            + (" AND " if where else " WHERE ")
            + "lat IS NOT NULL AND lng IS NOT NULL"
            " GROUP BY la, ln ORDER BY n DESC",
            params,
        ).fetchall()
        points = [
            {
                "lat": r["la"],
                "lng": r["ln"],
                "n": r["n"],
                "label": "%s, %s" % (r["city"], r["country"]),
            }
            for r in rows
        ]
        # Views antigas sem coordenadas: localiza pela cidade (com cache).
        legacy = conn.execute(
            "SELECT city, country, COUNT(*) AS n FROM views " + where
            + (" AND " if where else " WHERE ")
            + "(lat IS NULL OR lng IS NULL)"
            " AND city NOT IN ('desconhecido', 'Local')"
            " GROUP BY city, country ORDER BY n DESC LIMIT 40",
            params,
        ).fetchall()
        sem_local = conn.execute(
            "SELECT COUNT(*) AS n FROM views " + where
            + (" AND " if where else " WHERE ")
            + "(lat IS NULL OR lng IS NULL)"
            " AND city IN ('desconhecido', 'Local')",
            params,
        ).fetchone()["n"]
        geocoded = 0
        for r in legacy:
            cached = conn.execute(
                "SELECT 1 FROM city_geo WHERE city = ? AND country = ?",
                (r["city"], r["country"]),
            ).fetchone()
            lat, lng = _geocode_city(conn, r["city"], r["country"])
            if not cached:
                geocoded += 1
                if geocoded < len(legacy):
                    time.sleep(1.1)  # política do Nominatim: máx. 1 req/s
            if lat is not None and lng is not None:
                points.append(
                    {
                        "lat": round(lat, 2),
                        "lng": round(lng, 2),
                        "n": r["n"],
                        "label": "%s, %s" % (r["city"], r["country"]),
                    }
                )
            else:
                sem_local += r["n"]
    finally:
        conn.close()

    # Funde pontos iguais (mesma cidade vinda dos dois caminhos).
    merged = {}
    for p in points:
        key = (p["lat"], p["lng"])
        if key in merged:
            merged[key]["n"] += p["n"]
        else:
            merged[key] = dict(p)
    points = sorted(merged.values(), key=lambda p: -p["n"])
    total = sum(p["n"] for p in points)

    options = '<option value="">Todas as páginas</option>' + "".join(
        '<option value="%s"%s>%s</option>'
        % (escape(f), " selected" if f == filename else "", escape(f))
        for f in files
    )
    top_rows = "".join(
        "<tr><td>%s</td><td>%d</td></tr>" % (escape(p["label"]), p["n"])
        for p in points[:15]
    ) or '<tr><td colspan="2">Nenhuma view localizada ainda.</td></tr>'

    html = (
        "<!DOCTYPE html><html><head><title>Mapa de calor — Meu HTML Host</title>"
        '<meta name="viewport" content="width=device-width, initial-scale=1">'
        '<link rel="stylesheet" href="https://unpkg.com/leaflet@1.9.4/dist/leaflet.css">'
        "<style>"
        "body { font-family: Arial, sans-serif; margin: 20px; background: #f4f4f9; color: #222; }"
        " .container { max-width: 1000px; margin: auto; padding: 24px; background: white;"
        " border-radius: 10px; box-shadow: 0 4px 8px rgba(0,0,0,0.1); }"
        " a { color: #5C5CFF; text-decoration: none; }"
        " #map { height: 62vh; min-height: 380px; border-radius: 10px; margin: 14px 0; z-index: 0; }"
        " select { font-size: 15px; padding: 8px; max-width: 100%; }"
        " table { border-collapse: collapse; width: 100%; margin: 10px 0; }"
        " th, td { border: 1px solid #ddd; padding: 8px; text-align: left; font-size: 14px; }"
        " th { background: #f0f0ff; } .muted { color: #666; font-size: 13px; }"
        "</style></head><body><div class='container'>"
        "<h1>🔥 Mapa de calor das visualizações</h1>"
        '<p><a href="/stats' + token_qs + '">← Voltar para as estatísticas</a></p>'
        '<form method="get" action="/stats/mapa">'
        + ('<input type="hidden" name="token" value="%s">' % escape(token) if token else "")
        + '<select name="file" onchange="this.form.submit()">' + options + "</select></form>"
        + "<p class='muted'>" + str(total) + " visualizações localizadas no mapa"
        + (" · " + str(sem_local) + " sem localização" if sem_local else "")
        + ". Quanto mais quente, mais views daquela região.</p>"
        '<div id="map"></div>'
        "<h2>Principais lugares</h2>"
        "<table><tr><th>Cidade, país</th><th>Views</th></tr>" + top_rows + "</table>"
        "<p class='muted'>Localização estimada pelo IP, em nível de cidade. "
        "Views antigas foram localizadas pelo nome da cidade.</p>"
        "</div>"
        '<script src="https://unpkg.com/leaflet@1.9.4/dist/leaflet.js"></script>'
        '<script src="https://unpkg.com/leaflet.heat@0.2.0/dist/leaflet-heat.js"></script>'
        "<script>"
        "const pontos = " + json.dumps(points, ensure_ascii=False) + ";"
        "const map = L.map('map');"
        "L.tileLayer('https://server.arcgisonline.com/ArcGIS/rest/services/"
        "World_Street_Map/MapServer/tile/{z}/{y}/{x}',"
        " { attribution: 'Tiles © Esri', maxZoom: 18 }).addTo(map);"
        "if (pontos.length) {"
        "  const max = Math.max(...pontos.map(p => p.n));"
        "  L.heatLayer(pontos.map(p => [p.lat, p.lng, Math.max(0.25, p.n / max)]),"
        "    { radius: 28, blur: 20, maxZoom: 10 }).addTo(map);"
        "  pontos.slice(0, 30).forEach(p => {"
        "    L.circleMarker([p.lat, p.lng], { radius: 4, color: '#c0392b',"
        "      weight: 1, fillOpacity: 0.7 }).addTo(map)"
        "      .bindPopup('<strong>' + p.label + '</strong><br>' + p.n + ' views');"
        "  });"
        "  map.fitBounds(pontos.map(p => [p.lat, p.lng]), { padding: [40, 40] });"
        "} else { map.setView([-14.2, -51.9], 4); }"
        "</script></body></html>"
    )
    return html


if __name__ == "__main__":
    port = int(os.environ.get("PORT", 5000))
    app.run(host="0.0.0.0", port=port)
