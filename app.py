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

from flask import Flask, abort, jsonify, redirect, request, send_from_directory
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
        CREATE TABLE IF NOT EXISTS page_events (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            filename TEXT NOT NULL,
            session TEXT NOT NULL,
            kind TEXT NOT NULL,
            x_pct REAL,
            y_pct REAL,
            section TEXT NOT NULL DEFAULT '',
            value REAL,
            count INTEGER NOT NULL DEFAULT 0,
            sec_y REAL,
            sec_h REAL,
            viewport_w INTEGER NOT NULL DEFAULT 0,
            created_at TEXT NOT NULL
        );
        CREATE INDEX IF NOT EXISTS idx_events_filename_kind
            ON page_events(filename, kind);
        """
    )
    # Migração: coordenadas para o mapa de calor (bancos antigos não têm).
    for table in ("views", "geo_cache"):
        cols = {r[1] for r in conn.execute("PRAGMA table_info(%s)" % table)}
        if "lat" not in cols:
            conn.execute("ALTER TABLE %s ADD COLUMN lat REAL" % table)
            conn.execute("ALTER TABLE %s ADD COLUMN lng REAL" % table)
    cols = {r[1] for r in conn.execute("PRAGMA table_info(page_events)")}
    if "count" not in cols:
        conn.execute(
            "ALTER TABLE page_events ADD COLUMN count INTEGER NOT NULL DEFAULT 0"
        )
    if "sec_y" not in cols:
        conn.execute("ALTER TABLE page_events ADD COLUMN sec_y REAL")
        conn.execute("ALTER TABLE page_events ADD COLUMN sec_h REAL")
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

# ---------------------------------------------------------------------------
# Mapa de calor da página (cliques, rolagem e seções mais vistas)
#
# Um script leve é injetado nas páginas servidas em /view/<filename> e
# envia eventos para /track/<filename>: posição dos cliques (em % da
# página), profundidade máxima de rolagem por sessão e tempo de cada
# seção (títulos/elementos com id) visível na tela. Nenhum dado pessoal
# é coletado: só um id aleatório de sessão guardado no navegador.
# ---------------------------------------------------------------------------

TRACK_JS = """
<script>
(function () {
  var file = %s;
  var sid = null;
  try {
    sid = sessionStorage.getItem('mh_sid');
    if (!sid) {
      sid = Math.random().toString(36).slice(2) + Date.now().toString(36);
      sessionStorage.setItem('mh_sid', sid);
    }
  } catch (e) { sid = 'sem-storage'; }
  var queue = [];
  function docH() {
    return Math.max(document.documentElement.scrollHeight,
                    document.body ? document.body.scrollHeight : 0);
  }
  document.addEventListener('click', function (e) {
    var w = document.documentElement.clientWidth, h = docH();
    if (w > 0 && h > 0) {
      queue.push({t: 'click',
                  x: +(100 * e.pageX / w).toFixed(2),
                  y: +(100 * e.pageY / h).toFixed(2)});
    }
  }, true);
  var maxDepth = 0;
  function onScroll() {
    var h = docH();
    var d = h > 0 ? Math.min(100, 100 * (window.scrollY + window.innerHeight) / h) : 100;
    if (d > maxDepth) maxDepth = d;
  }
  window.addEventListener('scroll', onScroll, {passive: true});
  onScroll();
  var secTime = {}, secStart = {}, secViews = {}, secEls = {};
  function secName(el) {
    var t = (el.innerText || '').trim().replace(/\\s+/g, ' ').slice(0, 80);
    return t || el.id || el.tagName;
  }
  var secs = document.querySelectorAll('h1,h2,h3,section[id]');
  secs.forEach(function (el) {
    var n = secName(el);
    if (!secEls[n]) secEls[n] = el;
  });
  // Território de cada seção: do seu topo até o topo da próxima seção
  // (em percentual da altura da página), pra faixa de calor ficar no lugar certo.
  function secTerritory() {
    var h = docH() || 1, items = [];
    Object.keys(secEls).forEach(function (name) {
      var r = secEls[name].getBoundingClientRect();
      items.push({name: name, top: r.top + window.scrollY});
    });
    items.sort(function (a, b) { return a.top - b.top; });
    var out = {};
    items.forEach(function (it, i) {
      var end = i + 1 < items.length ? items[i + 1].top : h;
      out[it.name] = {
        y: +(100 * it.top / h).toFixed(1),
        h: +(100 * Math.max(end - it.top, 0) / h).toFixed(1)
      };
    });
    return out;
  }
  if ('IntersectionObserver' in window && secs.length) {
    var io = new IntersectionObserver(function (entries) {
      var now = Date.now();
      entries.forEach(function (en) {
        var name = secName(en.target);
        if (en.isIntersecting) {
          if (!secStart[name]) {
            secStart[name] = now;
            // Cada vez que a seção entra na tela conta uma visualização.
            secViews[name] = (secViews[name] || 0) + 1;
          }
        } else if (secStart[name]) {
          secTime[name] = (secTime[name] || 0) + (now - secStart[name]) / 1000;
          delete secStart[name];
        }
      });
    }, {threshold: 0.4});
    secs.forEach(function (el) { io.observe(el); });
  }
  function flush() {
    var now = Date.now();
    Object.keys(secStart).forEach(function (name) {
      secTime[name] = (secTime[name] || 0) + (now - secStart[name]) / 1000;
      secStart[name] = now;
    });
    var events = queue.splice(0, queue.length);
    events.push({t: 'scroll', depth: +maxDepth.toFixed(1)});
    var names = {};
    Object.keys(secTime).forEach(function (n) { names[n] = 1; });
    Object.keys(secViews).forEach(function (n) { names[n] = 1; });
    var territory = secTerritory();
    Object.keys(names).forEach(function (name) {
      var secs = secTime[name] || 0, views = secViews[name] || 0;
      if (secs >= 1 || views > 0) {
        var t = territory[name] || {};
        events.push({t: 'section', name: name,
                     secs: +secs.toFixed(1), views: views,
                     y: (t.y === undefined ? null : t.y),
                     h: (t.h === undefined ? null : t.h)});
      }
    });
    secTime = {}; secViews = {};
    if (!events.length) return;
    var payload = JSON.stringify({session: sid, vw: window.innerWidth, events: events});
    var url = '/track/' + encodeURIComponent(file);
    if (navigator.sendBeacon) {
      navigator.sendBeacon(url, new Blob([payload], {type: 'application/json'}));
    } else if (window.fetch) {
      fetch(url, {method: 'POST', headers: {'Content-Type': 'application/json'},
                  body: payload, keepalive: true});
    }
  }
  setInterval(flush, 10000);
  document.addEventListener('visibilitychange', function () {
    if (document.visibilityState === 'hidden') flush();
  });
  window.addEventListener('pagehide', flush);
})();
</script>
"""


@app.route("/view/<filename>")
def view_file(filename):
    path = safe_join(UPLOAD_FOLDER, filename)
    if path is None or not os.path.isfile(path):
        abort(404)
    # ?preview=1 é usado pelo relatório do mapa de calor: não registra
    # view nem injeta o script, para não poluir as estatísticas.
    preview = request.args.get("preview") == "1"
    if not preview:
        log_view(filename)
    with open(path, "rb") as f:
        content = f.read()
    if not preview:
        script = (TRACK_JS % json.dumps(filename)).encode("utf-8")
        idx = content.lower().rfind(b"</body>")
        if idx >= 0:
            content = content[:idx] + script + content[idx:]
        else:
            content = content + script
    return content, 200, {"Content-Type": "text/html; charset=utf-8"}


@app.route("/track/<filename>", methods=["POST"])
def track(filename):
    path = safe_join(UPLOAD_FOLDER, filename)
    if path is None or not os.path.isfile(path):
        abort(404)
    try:
        data = request.get_json(force=True, silent=True) or {}
        session = str(data.get("session", ""))[:64]
        vw = int(data.get("vw") or 0)
        events = data.get("events") or []
        if not session or not isinstance(events, list):
            return jsonify({"ok": False}), 400
        now = datetime.now(timezone.utc).isoformat()
        rows = []
        for ev in events[:200]:
            if not isinstance(ev, dict):
                continue
            kind = ev.get("t")
            try:
                if kind == "click":
                    x, y = float(ev.get("x")), float(ev.get("y"))
                    if 0 <= x <= 100 and 0 <= y <= 100:
                        rows.append((filename, session, "click", x, y, "", None, 0, None, None, vw, now))
                elif kind == "scroll":
                    depth = float(ev.get("depth"))
                    if 0 <= depth <= 100:
                        rows.append((filename, session, "scroll", None, None, "", depth, 0, None, None, vw, now))
                elif kind == "section":
                    name = str(ev.get("name", ""))[:120]
                    secs = float(ev.get("secs") or 0)
                    views = int(ev.get("views") or 0)
                    sec_y = ev.get("y")
                    sec_h = ev.get("h")
                    sec_y = float(sec_y) if sec_y is not None else None
                    sec_h = float(sec_h) if sec_h is not None else None
                    if sec_y is not None and not 0 <= sec_y <= 100:
                        sec_y = None
                    if sec_h is not None and not 0 <= sec_h <= 100:
                        sec_h = None
                    if name and 0 <= secs <= 86400 and 0 <= views <= 10000 \
                            and (secs > 0 or views > 0):
                        rows.append((filename, session, "section", None, None, name, secs, views, sec_y, sec_h, vw, now))
            except (TypeError, ValueError):
                continue
        if rows:
            conn = _get_db()
            try:
                conn.executemany(
                    "INSERT INTO page_events (filename, session, kind, x_pct,"
                    " y_pct, section, value, count, sec_y, sec_h, viewport_w,"
                    " created_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                    rows,
                )
                conn.commit()
            finally:
                conn.close()
    except Exception:
        pass
    return jsonify({"ok": True})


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
    # Fechado por padrão: sem STATS_TOKEN definido, ninguém acessa.
    if not STATS_TOKEN or request.args.get("token") != STATS_TOKEN:
        abort(403)
    token = request.args.get("token", "")
    token_qs = ("?token=" + quote(token)) if token else ""
    mapa_link = "/stats/mapa" + token_qs
    pagina_link = "/stats/pagina" + token_qs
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
        '<p><a href="/">← Voltar para o upload</a> · <a href="' + pagina_link + '">🔥 Mapa de calor da página</a>'
        ' · <a href="' + mapa_link + '">🗺️ Mapa de onde visualizam</a></p>'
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


def _published_files(conn):
    # Todas as páginas publicadas (disco ∪ já visualizadas), mais vistas
    # primeiro. Sem isso, uma página recém-publicada e ainda sem views
    # não aparece no seletor dos relatórios.
    viewed = {
        r["filename"]: r["n"]
        for r in conn.execute(
            "SELECT filename, COUNT(*) AS n FROM views GROUP BY filename"
        ).fetchall()
    }
    try:
        on_disk = [
            f
            for f in os.listdir(UPLOAD_FOLDER)
            if os.path.isfile(os.path.join(UPLOAD_FOLDER, f))
        ]
    except Exception:
        on_disk = []
    names = set(on_disk) | set(viewed)
    return sorted(names, key=lambda f: (-viewed.get(f, 0), f))


@app.route("/stats/mapa")
def stats_mapa():
    # Fechado por padrão: sem STATS_TOKEN definido, ninguém acessa.
    if not STATS_TOKEN or request.args.get("token") != STATS_TOKEN:
        abort(403)
    token = request.args.get("token", "")
    token_qs = ("?token=" + quote(token)) if token else ""
    filename = request.args.get("file", "")

    conn = _get_db()
    try:
        files = _published_files(conn)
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
        "<!DOCTYPE html><html><head><title>Mapa de onde visualizam — Meu HTML Host</title>"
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
        "<h1>🗺️ Mapa de onde visualizam</h1>"
        '<p><a href="/stats' + token_qs + '">← Estatísticas</a> · '
        '<a href="/stats/pagina' + token_qs + '">🔥 Mapa de calor da página</a></p>'
        '<form method="get" action="/stats/mapa">'
        + ('<input type="hidden" name="token" value="%s">' % escape(token) if token else "")
        + '<select name="file" onchange="this.form.submit()">' + options + "</select></form>"
        + ('<form method="post" action="/stats/apagar" '
           'onsubmit="return confirm(\'Apagar esta página publicada e suas '
           'estatísticas? Não tem volta.\')" style="margin:8px 0">'
           '<input type="hidden" name="token" value="%s">'
           '<input type="hidden" name="file" value="%s">'
           '<button type="submit" style="background:#c0392b;color:white;'
           'border:0;padding:8px 14px;border-radius:6px;cursor:pointer">'
           "🗑️ Apagar esta página</button></form>"
           % (escape(token), escape(filename)) if filename else "")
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


@app.route("/stats/apagar", methods=["POST"])
def stats_apagar():
    # Exclui uma página publicada e suas estatísticas. Só com a chave.
    token = request.form.get("token", "")
    if not STATS_TOKEN or token != STATS_TOKEN:
        abort(403)
    filename = os.path.basename(request.form.get("file", ""))
    if filename:
        path = safe_join(UPLOAD_FOLDER, filename)
        if path and os.path.isfile(path):
            os.remove(path)
        conn = _get_db()
        try:
            conn.execute("DELETE FROM views WHERE filename = ?", (filename,))
            conn.execute(
                "DELETE FROM page_events WHERE filename = ?", (filename,)
            )
            conn.commit()
        finally:
            conn.close()
    return redirect("/stats/pagina?token=" + quote(token))


@app.route("/stats/pagina")
def stats_pagina():
    # Mapa de calor da página: cliques sobre a página real, profundidade
    # de rolagem e seções que prendem mais atenção.
    # Fechado por padrão: sem STATS_TOKEN definido, ninguém acessa.
    if not STATS_TOKEN or request.args.get("token") != STATS_TOKEN:
        abort(403)
    token = request.args.get("token", "")
    token_qs = ("?token=" + quote(token)) if token else ""
    filename = request.args.get("file", "")
    device = request.args.get("device", "todos")
    if device not in ("todos", "celular", "computador"):
        device = "todos"
    # Calor por tempo de exibição (padrão) ou por cliques.
    calor = request.args.get("calor", "tempo")
    if calor not in ("tempo", "cliques"):
        calor = "tempo"
    device_sql = {
        "todos": "",
        "celular": " AND viewport_w > 0 AND viewport_w < 768",
        "computador": " AND viewport_w >= 768",
    }[device]

    conn = _get_db()
    try:
        files = _published_files(conn)
        if not filename and files:
            filename = files[0]
        clicks = []
        sessions = 0
        scroll_bands = []
        section_rows = []
        heat_bands = []
        if filename:
            clicks = [
                [r["x_pct"], r["y_pct"]]
                for r in conn.execute(
                    "SELECT x_pct, y_pct FROM page_events"
                    " WHERE filename = ? AND kind = 'click'" + device_sql
                    + " ORDER BY id DESC LIMIT 5000",
                    (filename,),
                ).fetchall()
            ]
            sessions = conn.execute(
                "SELECT COUNT(DISTINCT session) AS n FROM page_events"
                " WHERE filename = ?" + device_sql,
                (filename,),
            ).fetchone()["n"]
            depths = [
                r["d"]
                for r in conn.execute(
                    "SELECT MAX(value) AS d FROM page_events"
                    " WHERE filename = ? AND kind = 'scroll'" + device_sql
                    + " GROUP BY session",
                    (filename,),
                ).fetchall()
            ]
            if depths:
                for band in (25, 50, 75, 90, 100):
                    reached = sum(1 for d in depths if d >= band - 0.5)
                    scroll_bands.append(
                        ("Chegaram a %d%% da página" % band,
                         "%d de %d sessões (%d%%)" % (
                             reached, len(depths),
                             round(100 * reached / len(depths))))
                    )
            section_rows = [
                (
                    r["section"],
                    r["views"],
                    r["sessions"],
                    ("%d%%" % round(100 * r["sessions"] / sessions)) if sessions else "-",
                    "%.0fs" % (r["total"] / r["sessions"]) if r["sessions"] else "-",
                    "%.0fs" % r["total"],
                )
                for r in conn.execute(
                    "SELECT section, COUNT(DISTINCT session) AS sessions,"
                    " SUM(count) AS views, SUM(value) AS total FROM page_events"
                    " WHERE filename = ? AND kind = 'section'" + device_sql
                    + " GROUP BY section ORDER BY views DESC, total DESC LIMIT 20",
                    (filename,),
                ).fetchall()
            ]
            # Faixas de calor por tempo de exibição: posição média de cada
            # seção na página e tempo total que ficou na tela.
            band_rows = conn.execute(
                "SELECT section, AVG(sec_y) AS y, AVG(sec_h) AS h,"
                " SUM(value) AS total, SUM(count) AS views FROM page_events"
                " WHERE filename = ? AND kind = 'section' AND sec_y IS NOT NULL"
                + device_sql
                + " GROUP BY section ORDER BY y",
                (filename,),
            ).fetchall()
            max_total = max([r["total"] or 0 for r in band_rows] or [0])
            for r in band_rows:
                total = r["total"] or 0
                intensidade = (total / max_total) if max_total else 0
                heat_bands.append({
                    "section": r["section"],
                    "y": round(r["y"], 1),
                    "h": round(max(r["h"] or 0, 1.5), 1),
                    "total": total,
                    "views": r["views"] or 0,
                    "alpha": round(0.10 + 0.55 * intensidade, 2),
                })
    finally:
        conn.close()

    options = "".join(
        '<option value="%s"%s>%s</option>'
        % (escape(f), " selected" if f == filename else "", escape(f))
        for f in files
    )

    def device_link(key, label):
        qs = "?file=" + quote(filename) + "&device=" + key + "&calor=" + calor
        if token:
            qs += "&token=" + quote(token)
        style = "font-weight:bold" if device == key else ""
        return '<a href="/stats/pagina%s" style="%s">%s</a>' % (qs, style, label)

    def calor_link(key, label):
        qs = "?file=" + quote(filename) + "&device=" + device + "&calor=" + key
        if token:
            qs += "&token=" + quote(token)
        style = "font-weight:bold" if calor == key else ""
        return '<a href="/stats/pagina%s" style="%s">%s</a>' % (qs, style, label)

    def fmt_tempo(secs):
        secs = int(round(secs or 0))
        if secs < 60:
            return "%ds" % secs
        return "%dmin %02ds" % (secs // 60, secs % 60)

    bands_html = "".join(
        '<div class="faixa" style="top:%.1f%%;height:%.1f%%;'
        'background:linear-gradient(to bottom, rgba(255,60,0,0),'
        ' rgba(255,60,0,%.2f) 18%%, rgba(255,60,0,%.2f) 82%%,'
        ' rgba(255,60,0,0))">'
        '<span class="faixa-rotulo">%s · %s de exibição · %d visualizações</span>'
        "</div>"
        % (b["y"], b["h"], b["alpha"], b["alpha"],
           escape(b["section"][:60]), fmt_tempo(b["total"]), b["views"])
        for b in heat_bands
    )
    if calor == "tempo":
        overlay_html = bands_html or (
            '<div class="faixa-vazia">Ainda sem dados de tempo por seção '
            "nesta página. As faixas de calor aparecem conforme as visitas "
            "acontecem.</div>"
        )
        resumo = (
            str(sessions) + " sessões registradas. As faixas quentes mostram "
            "as partes da página com mais tempo de exibição."
        )
    else:
        overlay_html = '<canvas id="calor"></canvas>'
        resumo = (
            str(sessions) + " sessões · " + str(len(clicks))
            + " cliques registrados. As manchas quentes mostram onde clicam."
        )

    preview_url = "/view/" + quote(filename) + "?preview=1" if filename else ""
    html = (
        "<!DOCTYPE html><html><head><title>Mapa de calor da página — Meu HTML Host</title>"
        '<meta name="viewport" content="width=device-width, initial-scale=1">'
        "<style>"
        "body { font-family: Arial, sans-serif; margin: 20px; background: #f4f4f9; color: #222; }"
        " .container { max-width: 1000px; margin: auto; padding: 24px; background: white;"
        " border-radius: 10px; box-shadow: 0 4px 8px rgba(0,0,0,0.1); }"
        " a { color: #5C5CFF; text-decoration: none; }"
        " select { font-size: 15px; padding: 8px; max-width: 100%; }"
        " table { border-collapse: collapse; width: 100%; margin: 10px 0 25px 0; }"
        " th, td { border: 1px solid #ddd; padding: 8px; text-align: left; font-size: 14px; }"
        " th { background: #f0f0ff; } .muted { color: #666; font-size: 13px; }"
        " .wrap { position: relative; border: 1px solid #ddd; border-radius: 8px;"
        " overflow: hidden; margin: 14px 0; background: white; }"
        " .wrap iframe { width: 100%; border: 0; display: block; }"
        " .wrap canvas { position: absolute; left: 0; top: 0; pointer-events: none; }"
        " .faixa { position: absolute; left: 0; right: 0; pointer-events: none;"
        " min-height: 22px; }"
        " .faixa-rotulo { position: absolute; left: 8px; top: 4px;"
        " background: rgba(180,30,0,0.85); color: white; font-size: 12px;"
        " padding: 2px 8px; border-radius: 10px; max-width: 92%;"
        " white-space: nowrap; overflow: hidden; text-overflow: ellipsis; }"
        " .faixa-vazia { position: absolute; left: 0; right: 0; top: 0;"
        " background: rgba(255,243,205,0.95); color: #664d03; font-size: 14px;"
        " padding: 10px 14px; }"
        "</style></head><body><div class='container'>"
        "<h1>🔥 Mapa de calor da página</h1>"
        '<p><a href="/stats' + token_qs + '">← Estatísticas</a> · '
        '<a href="/stats/mapa' + token_qs + '">🗺️ Mapa de onde visualizam</a></p>'
        '<form method="get" action="/stats/pagina">'
        + ('<input type="hidden" name="token" value="%s">' % escape(token) if token else "")
        + '<input type="hidden" name="device" value="%s">' % device
        + '<input type="hidden" name="calor" value="%s">' % calor
        + '<select name="file" onchange="this.form.submit()">' + options + "</select></form>"
        + ('<form method="post" action="/stats/apagar" '
           'onsubmit="return confirm(\'Apagar esta página publicada e suas '
           'estatísticas? Não tem volta.\')" style="margin:8px 0">'
           '<input type="hidden" name="token" value="%s">'
           '<input type="hidden" name="file" value="%s">'
           '<button type="submit" style="background:#c0392b;color:white;'
           'border:0;padding:8px 14px;border-radius:6px;cursor:pointer">'
           "🗑️ Apagar esta página</button></form>"
           % (escape(token), escape(filename)) if filename else "")
        + "<p>Calor por: " + " · ".join([
            calor_link("tempo", "Tempo de exibição"),
            calor_link("cliques", "Cliques"),
        ]) + "</p>"
        + "<p>Aparelho: " + " · ".join([
            device_link("todos", "Todos"),
            device_link("celular", "Celular"),
            device_link("computador", "Computador"),
        ]) + "</p>"
        + "<p class='muted'>" + resumo + "</p>"
        + ('<div class="wrap"><iframe id="pagina" src="' + preview_url + '"></iframe>'
           + overlay_html + "</div>" if filename else
           "<p>Nenhuma página publicada ainda.</p>")
        + "<h2>Até onde rolam</h2>"
        + _table(["Profundidade", "Sessões"], scroll_bands)
        + "<h2>Seções mais visualizadas</h2>"
        + _table(["Seção", "Vezes visualizada", "Sessões que viram",
                  "% das sessões", "Tempo médio", "Tempo total"],
                 section_rows)
        + "<p class='muted'>Cliques, rolagem e tempo por seção são coletados "
        "automaticamente nas páginas publicadas, sem dados pessoais. "
        "Páginas antigas só passam a coletar a partir desta atualização.</p>"
        "</div><script>"
        "const cliques = " + json.dumps(clicks) + ";"
        "const iframe = document.getElementById('pagina');"
        "const canvas = document.getElementById('calor');"
        "function desenhar() {"
        "  if (!iframe) return;"
        "  let h = 0;"
        "  try {"
        "    const doc = iframe.contentDocument;"
        "    h = Math.max(doc.documentElement.scrollHeight,"
        "                 doc.body ? doc.body.scrollHeight : 0);"
        "    iframe.style.height = h + 'px';"
        "  } catch (e) { return; }"
        "  if (!canvas) return;"
        "  canvas.width = iframe.clientWidth; canvas.height = h;"
        "  canvas.style.width = iframe.clientWidth + 'px';"
        "  canvas.style.height = h + 'px';"
        "  const ctx = canvas.getContext('2d');"
        "  ctx.clearRect(0, 0, canvas.width, canvas.height);"
        "  const r = Math.max(24, canvas.width * 0.045);"
        "  cliques.forEach(function (c) {"
        "    const x = c[0] / 100 * canvas.width, y = c[1] / 100 * canvas.height;"
        "    const g = ctx.createRadialGradient(x, y, 0, x, y, r);"
        "    g.addColorStop(0, 'rgba(255,0,0,0.35)');"
        "    g.addColorStop(0.5, 'rgba(255,140,0,0.22)');"
        "    g.addColorStop(1, 'rgba(255,200,0,0)');"
        "    ctx.fillStyle = g;"
        "    ctx.beginPath(); ctx.arc(x, y, r, 0, 6.2832); ctx.fill();"
        "  });"
        "}"
        "if (iframe) { iframe.addEventListener('load', function () {"
        "  desenhar(); setTimeout(desenhar, 800); setTimeout(desenhar, 2500); }); }"
        "window.addEventListener('resize', desenhar);"
        "</script></body></html>"
    )
    return html


if __name__ == "__main__":
    port = int(os.environ.get("PORT", 5000))
    app.run(host="0.0.0.0", port=port)
