#!/usr/bin/env python3
from __future__ import annotations

import html
import json
import logging
import os
import sqlite3
import time
from typing import Any, Dict, Iterable, List, Optional, Tuple

from logging_setup import setup_logging
from modular_control.event_views import normalize_event_payload

from fastapi import FastAPI, Request
from fastapi.responses import HTMLResponse, Response, StreamingResponse, RedirectResponse


logger = logging.getLogger("ui")


def _env(name: str, default: str = "") -> str:
    v = os.getenv(name)
    return default if v is None else v


def _env_int(name: str, default: int) -> int:
    v = os.getenv(name)
    if v is None or v == "":
        return default
    try:
        return int(v)
    except Exception:
        return default


def _env_bool(name: str, default: str = "0") -> bool:
    v = _env(name, default).strip().lower()
    return v in ("1", "true", "yes", "y", "on")


def _q_int(request: Request, *names: str, default: Optional[int] = None) -> Optional[int]:
    # Parse int from query params for any of the given names.
    qp = request.query_params
    for n in names:
        if n in qp:
            raw = str(qp.get(n, "")).strip()
            if raw == "":
                continue
            try:
                return int(raw)
            except Exception:
                return default
    return default


def _q_bool(request: Request, *names: str, default: bool = False) -> bool:
    qp = request.query_params
    for n in names:
        if n in qp:
            raw = str(qp.get(n, "")).strip().lower()
            if raw in ("1", "true", "yes", "y", "on"):
                return True
            if raw in ("0", "false", "no", "n", "off"):
                return False
            # presence without value => True
            return True
    return default


API_UPSTREAM = _env("UI_API_UPSTREAM", _env("UI_API_BASE", "http://127.0.0.1:8001")).rstrip("/")
UI_PROXY_API = _env_bool("UI_PROXY_API", "1")
DB_PATH = _env("UI_DB_PATH", _env("API_DB_PATH", _env("INGEST_DB_PATH", "data/events.sqlite3")))
UI_REFRESH_SEC_DEFAULT = _env_int("UI_REFRESH_SEC", 0)
BUILD_ID = _env("UI_BUILD_ID", str(int(time.time())))
UI_REACT_CDN_FALLBACK = _env_bool("UI_REACT_CDN_FALLBACK", "1")

BASE_DIR = os.path.dirname(os.path.abspath(__file__))
STATIC_DIR = os.path.join(BASE_DIR, "ui_static")
VENDOR_DIR = os.path.join(STATIC_DIR, "vendor")

app = FastAPI(title="Modular Energy Control UI")
_httpx_client = None  # created lazily on first request


def _hop_by_hop_headers() -> set:
    return {
        "connection",
        "keep-alive",
        "proxy-authenticate",
        "proxy-authorization",
        "te",
        "trailers",
        "transfer-encoding",
        "upgrade",
        "host",
    }


def _filter_headers(headers: Iterable[tuple[str, str]]) -> Dict[str, str]:
    bad = _hop_by_hop_headers()
    out: Dict[str, str] = {}
    for k, v in headers:
        lk = k.lower()
        if lk in bad:
            continue
        out[k] = v
    return out


async def _get_httpx():
    global _httpx_client
    if _httpx_client is None:
        import httpx

        _httpx_client = httpx.AsyncClient(timeout=None)
    return _httpx_client


@app.on_event("shutdown")
async def _shutdown_httpx() -> None:
    global _httpx_client
    if _httpx_client is not None:
        try:
            await _httpx_client.aclose()
        finally:
            _httpx_client = None


@app.api_route("/api/{path:path}", methods=["GET", "POST", "PUT", "PATCH", "DELETE", "OPTIONS"])  # type: ignore[misc]
async def proxy_api(path: str, request: Request) -> Response:
    if not UI_PROXY_API:
        return Response(status_code=404, content=b"UI_PROXY_API disabled")

    url = f"{API_UPSTREAM}/api/{path}"

    client = await _get_httpx()

    body = await request.body()
    headers = _filter_headers(request.headers.items())
    params = dict(request.query_params)

    accept = (request.headers.get("accept") or "").lower()
    want_stream = path.startswith("sse/") or ("text/event-stream" in accept)

    try:
        req = client.build_request(
            request.method,
            url,
            params=params,
            content=body if body else None,
            headers=headers,
        )

        if not want_stream:
            resp = await client.send(req, stream=False)
            resp_headers = _filter_headers(resp.headers.items())
            resp_headers.setdefault("cache-control", "no-store")
            return Response(
                content=resp.content,
                status_code=resp.status_code,
                headers=resp_headers,
                media_type=resp.headers.get("content-type"),
            )

        resp = await client.send(req, stream=True)
        resp_headers = _filter_headers(resp.headers.items())
        resp_headers.pop("content-length", None)
        resp_headers.setdefault("cache-control", "no-cache")
        resp_headers.setdefault("x-accel-buffering", "no")

        async def gen():
            try:
                async for chunk in resp.aiter_bytes():
                    if chunk:
                        yield chunk
            finally:
                await resp.aclose()

        return StreamingResponse(
            gen(),
            status_code=resp.status_code,
            headers=resp_headers,
            media_type=resp.headers.get("content-type"),
        )
    except Exception as e:
        logger.exception("proxy_api upstream error method=%s path=%s url=%s", request.method, path, url)
        return Response(status_code=502, content=f"Upstream API error: {e}".encode("utf-8"))


def _db_connect(db_path: str) -> sqlite3.Connection:
    conn = sqlite3.connect(db_path, check_same_thread=False)
    conn.row_factory = sqlite3.Row
    try:
        conn.execute("PRAGMA journal_mode=WAL")
        conn.execute("PRAGMA synchronous=NORMAL")
    except Exception:
        pass
    return conn


def _row_to_event(row: sqlite3.Row) -> Dict[str, Any]:
    d: Dict[str, Any] = dict(row)
    data_json = d.get("data_json")
    if isinstance(data_json, str):
        try:
            d["data"] = json.loads(data_json)
        except Exception:
            d["data"] = None
    else:
        d["data"] = None
    return d


def _load_latest_and_recent(limit: int = 50) -> Tuple[Optional[Dict[str, Any]], List[Dict[str, Any]], Optional[str]]:
    try:
        conn = _db_connect(DB_PATH)
    except Exception as e:
        logger.exception("db open failed db=%s", DB_PATH)
        return None, [], f"db open failed: {e}"

    try:
        latest_row = conn.execute("SELECT * FROM events ORDER BY id DESC LIMIT 1").fetchone()
        latest = _row_to_event(latest_row) if latest_row else None
        rows = conn.execute(
            "SELECT id, ts_local, export_costs, want_pct, want_enabled, reason, data_json FROM events ORDER BY id DESC LIMIT ?",
            (int(limit),),
        ).fetchall()
        recent = [_row_to_event(r) for r in rows]
        return latest, recent, None
    except Exception as e:
        logger.exception("db query failed db=%s", DB_PATH)
        return None, [], f"db query failed: {e}"
    finally:
        try:
            conn.close()
        except Exception:
            pass


def _html_escape(s: Any) -> str:
    if s is None:
        return "-"
    return html.escape(str(s))


def _extract_display(latest: Optional[Dict[str, Any]]) -> Dict[str, str]:
    out: Dict[str, str] = {
        "export_costs": "-",
        "want_limit": "-",
        "want_enabled": "-",
        "reason": "-",
        "write": "-",
        "amber_feedin": "-",
        "amber_import": "-",
        "amber_age": "-",
        "amber_end": "-",
        "alpha_soc": "-",
        "alpha_pload": "-",
        "alpha_pbat": "-",
        "alpha_pgrid": "-",
        "alpha_age": "-",
        "gw_gen": "-",
        "gw_feed": "-",
        "gw_temp": "-",
        "gw_meter": "-",
        "gw_wifi": "-",
    }
    if not latest:
        return out

    data = normalize_event_payload(latest.get("data") or {})
    sources = (data.get("sources") or {}) if isinstance(data, dict) else {}
    decision = (data.get("decision") or {}) if isinstance(data, dict) else {}
    act = (data.get("actuation") or {}) if isinstance(data, dict) else {}

    amber = sources.get("amber") or {}
    alpha = sources.get("alpha") or {}
    goodwe = sources.get("goodwe") or {}

    def _fmt(v: Any, suf: str = "") -> str:
        if v is None:
            return "-"
        return f"{v}{suf}"

    export_costs = decision.get("export_costs")
    out["export_costs"] = "true (costs)" if export_costs else "false (ok)"

    want_pct = decision.get("want_pct", latest.get("want_pct"))
    target_w = decision.get("target_w")
    if target_w:
        out["want_limit"] = f"{want_pct}% (~{target_w}W)"
    else:
        out["want_limit"] = _fmt(want_pct, "%")

    out["want_enabled"] = _fmt(decision.get("want_enabled", latest.get("want_enabled")))
    out["reason"] = _fmt(decision.get("reason", latest.get("reason")))

    if act.get("write_attempted"):
        out["write"] = "ok" if act.get("write_ok") else ("failed: " + _fmt(act.get("write_error")))
    else:
        out["write"] = "not attempted"

    out["amber_feedin"] = _fmt(amber.get("feedin_c"), "c")
    out["amber_import"] = _fmt(amber.get("import_c"), "c")
    out["amber_age"] = _fmt(amber.get("age_s"), "s")
    out["amber_end"] = _fmt(amber.get("interval_end_utc"))

    out["alpha_soc"] = _fmt(alpha.get("soc_pct"), "%")
    out["alpha_pload"] = _fmt(alpha.get("pload_w"), "W")
    out["alpha_pbat"] = _fmt(alpha.get("pbat_w"), "W")
    out["alpha_pgrid"] = _fmt(alpha.get("pgrid_w"), "W")
    out["alpha_age"] = _fmt(alpha.get("age_s"), "s")

    out["gw_gen"] = _fmt(goodwe.get("gen_w"), "W")
    out["gw_feed"] = _fmt(goodwe.get("feed_w"), "W")
    out["gw_temp"] = _fmt(goodwe.get("temp_c"), "C")
    out["gw_meter"] = _fmt(goodwe.get("meter_ok"))
    out["gw_wifi"] = _fmt(goodwe.get("wifi_pct"), "%")
    return out


_HTML_TEMPLATE = """<!doctype html>
<html lang="en">
<head>
  <meta charset="utf-8" />
  <meta name="viewport" content="width=device-width, initial-scale=1" />
  <meta http-equiv="Cache-Control" content="no-store" />
  <meta http-equiv="Pragma" content="no-cache" />
  __META_REFRESH__
  <title>Modular Energy Control - Live</title>
  <style>
    body { font-family: system-ui, -apple-system, Segoe UI, Roboto, sans-serif; margin: 0; background: #0b0f14; color: #e6edf3; }
    header { padding: 12px 16px; border-bottom: 1px solid #202938; display: flex; gap: 12px; align-items: baseline; }
    header h1 { font-size: 16px; margin: 0; font-weight: 600; }
    header .status { font-size: 12px; opacity: 0.85; }
    main { padding: 16px; display: grid; gap: 12px; grid-template-columns: 1fr; }
    .grid { display: grid; gap: 12px; grid-template-columns: repeat(auto-fit, minmax(260px, 1fr)); }
    .card { background: #0f1723; border: 1px solid #202938; border-radius: 10px; padding: 12px; }
    .card h2 { font-size: 13px; margin: 0 0 8px; opacity: 0.9; }
    .kv { display: grid; grid-template-columns: 140px 1fr; gap: 4px 10px; font-size: 13px; }
    .kv div:nth-child(odd) { opacity: 0.75; }
    .log { font-family: ui-monospace, SFMono-Regular, Menlo, Monaco, Consolas, monospace; font-size: 12px; white-space: pre; overflow: auto; max-height: 40vh; }
    table { width: 100%; border-collapse: collapse; font-size: 12px; }
    th, td { border-bottom: 1px solid #202938; padding: 6px 8px; text-align: left; }
    th { opacity: 0.8; font-weight: 600; }
    .muted { opacity: 0.7; }
    .err { border-color: rgba(248, 81, 73, 0.55); background: rgba(248, 81, 73, 0.08); border: 1px solid rgba(248, 81, 73, 0.55); border-radius: 10px; padding: 12px; }
    .err pre { margin: 0; white-space: pre-wrap; word-break: break-word; }
    .build { margin-left: auto; opacity: 0.55; font-size: 11px; }
    .small { font-size: 12px; opacity: 0.8; }
  </style>
</head>
<body data-build="__BUILD__" data-mode="__MODE__">
  <header>
    <h1>Modular Energy Control - Live</h1>
    <div class="status" id="status">__STATUS__</div>
    <div class="build">build: __BUILD__</div>
  </header>

  <main>
    <div class="card">
      <h2>Info</h2>
      <div class="small">DB: __DB_PATH__</div>
      <div class="small">Mode: __MODE__</div>
      <div class="small">Refresh: __REFRESH_LABEL__</div>
      <div class="small">Tip: For server-only refresh use <code>/classic?refresh=2</code> (or <code>/classic?UI_REFRESH_SEC=2</code>). For SSE live mode use <code>/classic</code> (no refresh).</div>
    </div>

    __DB_ERROR__

    <div class="err" id="uiError" style="display:none;">
      <h2>UI error</h2>
      <pre id="uiErrorText"></pre>
    </div>

    <div class="grid">
      <div class="card">
        <h2>Decision</h2>
        <div class="kv">
          <div>export_costs</div><div id="export_costs" class="muted">__export_costs__</div>
          <div>want_limit</div><div id="want_limit" class="muted">__want_limit__</div>
          <div>want_enabled</div><div id="want_enabled" class="muted">__want_enabled__</div>
          <div>reason</div><div id="reason" class="muted">__reason__</div>
          <div>write</div><div id="write" class="muted">__write__</div>
        </div>
      </div>

      <div class="card">
        <h2>Amber</h2>
        <div class="kv">
          <div>feedIn</div><div id="amber_feedin" class="muted">__amber_feedin__</div>
          <div>import</div><div id="amber_import" class="muted">__amber_import__</div>
          <div>age</div><div id="amber_age" class="muted">__amber_age__</div>
          <div>interval_end</div><div id="amber_end" class="muted">__amber_end__</div>
        </div>
      </div>

      <div class="card">
        <h2>AlphaESS</h2>
        <div class="kv">
          <div>SOC</div><div id="alpha_soc" class="muted">__alpha_soc__</div>
          <div>pload</div><div id="alpha_pload" class="muted">__alpha_pload__</div>
          <div>pbat</div><div id="alpha_pbat" class="muted">__alpha_pbat__</div>
          <div>pgrid</div><div id="alpha_pgrid" class="muted">__alpha_pgrid__</div>
          <div>age</div><div id="alpha_age" class="muted">__alpha_age__</div>
        </div>
      </div>

      <div class="card">
        <h2>GoodWe</h2>
        <div class="kv">
          <div>gen</div><div id="gw_gen" class="muted">__gw_gen__</div>
          <div>feed</div><div id="gw_feed" class="muted">__gw_feed__</div>
          <div>temp</div><div id="gw_temp" class="muted">__gw_temp__</div>
          <div>meterOK</div><div id="gw_meter" class="muted">__gw_meter__</div>
          <div>wifi</div><div id="gw_wifi" class="muted">__gw_wifi__</div>
        </div>
      </div>
    </div>

    <div class="card">
      <h2>Live stream</h2>
      <div class="log" id="log"></div>
    </div>

    <div class="card">
      <h2>Recent events</h2>
      <table>
        <thead>
          <tr>
            <th>id</th>
            <th>ts_local</th>
            <th>feedIn</th>
            <th>export_costs</th>
            <th>want_pct</th>
            <th>reason</th>
          </tr>
        </thead>
        <tbody id="rows">__ROWS__</tbody>
      </table>
    </div>

    __SCRIPT_TAG__
  </main>
</body>
</html>
"""

_JS_TEMPLATE = """(function() {
  function $(id) { return document.getElementById(id); }

  function showError(msg) {
    var box = $('uiError');
    var pre = $('uiErrorText');
    if (box && pre) { box.style.display = 'block'; pre.textContent = msg; }
  }

  window.addEventListener('error', function(e) {
    showError('error: ' + e.message + '\\n' + e.filename + ':' + e.lineno + ':' + e.colno);
  });
  window.addEventListener('unhandledrejection', function(e) {
    showError('unhandledrejection: ' + String(e.reason));
  });

  function fmt(x, suffix) {
    if (suffix === undefined) suffix = '';
    if (x === null || x === undefined) return '—';
    return String(x) + suffix;
  }

  function toNum(x) {
    var n = Number(x);
    return (isFinite(n) ? n : null);
  }



  // Live "age" counters: age_s is captured at event time. We tick it locally between SSE updates.
  var ageBase = {
    amber: { baseAge: null, baseTs: null },
    alpha: { baseAge: null, baseTs: null }
  };

  function setAgeBase(key, age_s, eventTsMs) {
    var a = toNum(age_s);
    var t = toNum(eventTsMs);
    if (a === null || t === null) return;
    ageBase[key] = { baseAge: a, baseTs: t };
  }

  function calcAgeSeconds(key) {
    var b = ageBase[key];
    if (!b || b.baseAge === null || b.baseTs === null) return null;
    var now = Date.now();
    var delta = (now - b.baseTs) / 1000.0;
    var val = b.baseAge + delta;
    if (!isFinite(val)) return null;
    if (val < 0) val = 0;
    return Math.floor(val);
  }

  function renderAgesNow() {
    var a = calcAgeSeconds('amber');
    if (a !== null && $('amber_age')) $('amber_age').textContent = String(a) + 's';
    var b2 = calcAgeSeconds('alpha');
    if (b2 !== null && $('alpha_age')) $('alpha_age').textContent = String(b2) + 's';
  }

  // Tick once per second (does nothing until bases are set).
  setInterval(renderAgesNow, 1000);

    var seenIds = {};

  function seedSeenIds() {
    var rows = $('rows');
    if (!rows || !rows.children) return;
    for (var i = 0; i < rows.children.length; i++) {
      var tr = rows.children[i];
      try {
        var tds = tr.getElementsByTagName('td');
        if (!tds || tds.length < 1) continue;
        var id = parseInt((tds[0].textContent || '').trim(), 10);
        if (!isNaN(id)) seenIds[id] = true;
      } catch (e) {}
    }
  }

  function addRow(e) {
    if (!e || e.id === null || e.id === undefined) return;
    var id = parseInt(e.id, 10);
    if (isNaN(id)) return;
    if (seenIds[id]) return;
    seenIds[id] = true;

    var d = e.data || {};
    var sources = d.sources || {};
    var amber = sources.amber || {};
    var dec = d.decision || {};

    var tr = document.createElement('tr');
    tr.setAttribute('data-id', String(id));
    tr.innerHTML =
      '<td>' + fmt(id) + '</td>' +
      '<td>' + fmt(e.ts_local) + '</td>' +
      '<td>' + fmt(amber.feedin_c, 'c') + '</td>' +
      '<td>' + String(dec.export_costs) + '</td>' +
      '<td>' + fmt(dec.want_pct, '%') + '</td>' +
      '<td>' + String((dec.reason || '')).slice(0, 80) + '</td>';

    var rows = $('rows');
    if (!rows) return;
    if (rows.firstChild) rows.insertBefore(tr, rows.firstChild);
    else rows.appendChild(tr);

    while (rows.children.length > 50) {
      var last = rows.lastChild;
      if (!last) break;
      try {
        var tds = last.getElementsByTagName('td');
        if (tds && tds.length) {
          var lastId = parseInt((tds[0].textContent || '').trim(), 10);
          if (!isNaN(lastId)) delete seenIds[lastId];
        }
      } catch (e) {}
      rows.removeChild(last);
    }
  }

function appendLog(line) {
    var el = $('log');
    if (!el) return;
    el.textContent += line + String.fromCharCode(10);
    el.scrollTop = el.scrollHeight;
  }

  function setStatus(text) {
    var st = $('status');
    if (st) st.textContent = text;
  }

  // Prove JS executed (watch ui_server logs for /js_ping).
  try { (new Image()).src = '/js_ping?t=' + (new Date().getTime()); } catch (e) {}

  function renderEvent(e) {
    var d = e.data || {};
    var sources = d.sources || {};
    var amber = sources.amber || {};
    var alpha = sources.alpha || {};
    var gw = sources.goodwe || {};
    var dec = d.decision || {
      export_costs: Boolean(e.export_costs),
      want_pct: e.want_pct,
      want_enabled: e.want_enabled,
      reason: e.reason
    };
    var act = d.actuation || {};

    if ($('export_costs')) $('export_costs').textContent = dec.export_costs ? 'true (costs)' : 'false (ok)';
    if ($('want_limit')) $('want_limit').textContent = fmt(dec.want_pct, '%');
    if ($('want_enabled')) $('want_enabled').textContent = fmt(dec.want_enabled);
    if ($('reason')) $('reason').textContent = fmt(dec.reason);
    if ($('write')) $('write').textContent = act.write_attempted ? (act.write_ok ? 'ok' : ('failed: ' + fmt(act.write_error))) : 'not attempted';

    if ($('amber_feedin')) $('amber_feedin').textContent = fmt(amber.feedin_c, 'c');
    if ($('amber_import')) $('amber_import').textContent = fmt(amber.import_c, 'c');
    setAgeBase('amber', amber.age_s, (d && d.ts_epoch_ms) ? d.ts_epoch_ms : (e.ts_epoch_ms || null));
    if ($('amber_end')) $('amber_end').textContent = fmt(amber.interval_end_utc);

    if ($('alpha_soc')) $('alpha_soc').textContent = fmt(alpha.soc_pct, '%');
    if ($('alpha_pload')) $('alpha_pload').textContent = fmt(alpha.pload_w, 'W');
    if ($('alpha_pbat')) $('alpha_pbat').textContent = fmt(alpha.pbat_w, 'W');
    if ($('alpha_pgrid')) $('alpha_pgrid').textContent = fmt(alpha.pgrid_w, 'W');
    setAgeBase('alpha', alpha.age_s, (d && d.ts_epoch_ms) ? d.ts_epoch_ms : (e.ts_epoch_ms || null));
    renderAgesNow();

    if ($('gw_gen')) $('gw_gen').textContent = fmt(gw.gen_w, 'W');
    if ($('gw_feed')) $('gw_feed').textContent = fmt(gw.feed_w, 'W');
    if ($('gw_temp')) $('gw_temp').textContent = fmt(gw.temp_c, 'C');
    if ($('gw_meter')) $('gw_meter').textContent = fmt(gw.meter_ok);
    if ($('gw_wifi')) $('gw_wifi').textContent = fmt(gw.wifi_pct, '%');

    appendLog('[' + fmt(e.ts_local) + '] feedIn=' + fmt(amber.feedin_c,'c') + ' export_costs=' + String(dec.export_costs) + ' want=' + fmt(dec.want_pct,'%') + ' reason=' + String(dec.reason || ''));
  }

  function httpGetJson(url, onOk, onErr) {
    try {
      var xhr = new XMLHttpRequest();
      xhr.open('GET', url, true);
      xhr.setRequestHeader('Cache-Control', 'no-store');
      xhr.onreadystatechange = function() {
        if (xhr.readyState !== 4) return;
        if (xhr.status >= 200 && xhr.status < 300) {
          try { onOk(JSON.parse(xhr.responseText)); } catch (e) { onErr('JSON parse failed: ' + e); }
        } else {
          onErr('HTTP ' + xhr.status + ' ' + xhr.statusText + ' body=' + xhr.responseText);
        }
      };
      xhr.send(null);
    } catch (e) { onErr('XHR failed: ' + e); }
  }

  var lastId = 0;
  var es = null;
  var reconnectTimer = null;

  function connectSSE() {
    if (es) { try { es.close(); } catch (e) {} es = null; }
    var url = '/api/sse/events?after_id=' + String(lastId);
    appendLog('connecting SSE: ' + url);
    setStatus('connecting SSE (after_id=' + String(lastId) + ')');

    try { es = new EventSource(url); }
    catch (e) { setStatus('EventSource failed: ' + e); return; }

    es.addEventListener('event', function(msg) {
      try {
        var ev = JSON.parse(msg.data);
        if (ev && ev.id) lastId = Math.max(lastId, ev.id);
        renderEvent(ev);
        addRow(ev);
        setStatus('connected (last id: ' + String(lastId) + ')');
      } catch (e) { showError('SSE parse/render error: ' + e + '\\nraw: ' + msg.data); }
    });

    es.onerror = function() {
      setStatus('SSE disconnected - retrying...');
      if (reconnectTimer) return;
      reconnectTimer = setTimeout(function() { reconnectTimer = null; connectSSE(); }, 2000);
    };
  }

  function init() {
    var build = document.body ? document.body.getAttribute('data-build') : '';
    var mode = document.body ? document.body.getAttribute('data-mode') : '';
    setStatus('js running (mode ' + mode + ', build ' + build + ')');
    seedSeenIds();

    httpGetJson('/api/events/latest', function(e) {
      lastId = e.id || 0;
      renderEvent(e);
      addRow(e);
      setStatus('api ok (latest id: ' + String(lastId) + ') - connecting SSE...');
      connectSSE();
    }, function(err) {
      showError('GET /api/events/latest failed: ' + err);
      setStatus('api failed - using server render only');
    });
  }

  try { init(); } catch (e) { showError('init threw: ' + e); }
})();"""
_REACT_HTML_TEMPLATE = """<!doctype html>
<html lang="en">
<head>
  <meta charset="utf-8" />
  <meta name="viewport" content="width=device-width, initial-scale=1" />
  <meta http-equiv="Cache-Control" content="no-store" />
  <meta http-equiv="Pragma" content="no-cache" />
  <title>Modular Energy Control - React</title>
  <style>
    :root {
      --bg: #0b0f14;
      --panel: #0f1723;
      --border: #202938;
      --text: #e6edf3;
      --muted: rgba(230,237,243,0.72);
      --bad: rgba(248, 81, 73, 0.95);
      --warn: rgba(245, 159, 0, 0.95);
      --ok: rgba(63, 185, 80, 0.95);
    }
    body { margin: 0; background: var(--bg); color: var(--text); font-family: system-ui, -apple-system, Segoe UI, Roboto, sans-serif; }
    header { padding: 12px 16px; border-bottom: 1px solid var(--border); display:flex; align-items: baseline; gap: 12px; }
    header h1 { font-size: 16px; margin: 0; font-weight: 600; }
    header .status { font-size: 12px; opacity: 0.85; }
    header .build { margin-left: auto; opacity: 0.55; font-size: 11px; }
    main { padding: 16px; display: grid; gap: 12px; }
    .grid { display: grid; gap: 12px; grid-template-columns: repeat(auto-fit, minmax(260px, 1fr)); }
    .card { background: var(--panel); border: 1px solid var(--border); border-radius: 10px; padding: 12px; }
    .card h2 { font-size: 13px; margin: 0 0 8px; opacity: 0.9; }
    .kv { display: grid; grid-template-columns: 140px 1fr; gap: 4px 10px; font-size: 13px; }
    .kv div:nth-child(odd) { opacity: 0.75; }
    .row { display:flex; gap: 10px; align-items: center; flex-wrap: wrap; }
    .btn { border: 1px solid var(--border); background: rgba(255,255,255,0.02); color: var(--text); border-radius: 8px; padding: 6px 10px; cursor:pointer; font-size: 12px; }
    .btn:hover { background: rgba(255,255,255,0.04); }
    .sel { border: 1px solid var(--border); background: rgba(255,255,255,0.02); color: var(--text); border-radius: 8px; padding: 6px 10px; font-size: 12px; }
    .muted { color: var(--muted); }
    .summaryBtn { list-style: none; }
    .summaryBtn::-webkit-details-marker { display: none; }
    .summaryBtn::marker { content: ''; }
    .topMeta { display:grid; gap: 6px; margin-top: 10px; padding-top: 10px; border-top: 1px solid var(--border); }
    .pill { font-size: 11px; padding: 2px 8px; border-radius: 999px; border: 1px solid var(--border); }
    .pill.ok { border-color: rgba(63,185,80,0.35); color: rgba(63,185,80,0.95); background: rgba(63,185,80,0.07); }
    .pill.warn { border-color: rgba(245,159,0,0.35); color: rgba(245,159,0,0.95); background: rgba(245,159,0,0.07); }
    .pill.bad { border-color: rgba(248,81,73,0.35); color: rgba(248,81,73,0.95); background: rgba(248,81,73,0.07); }
    .chartWrap { display:grid; gap: 8px; }
    .chartHead { display:flex; gap: 10px; align-items: baseline; flex-wrap: wrap; }
    .legend { display:flex; gap: 10px; flex-wrap: wrap; font-size: 12px; opacity: 0.95; }
    .legend label { display:flex; gap: 6px; align-items:center; cursor:pointer; }
    .legend .sw { width: 10px; height: 10px; border-radius: 2px; background: rgba(255,255,255,0.35); border: 1px solid rgba(255,255,255,0.15); }
    .svgBox { width: 100%; height: 220px; border: 1px solid var(--border); border-radius: 10px; background: rgba(0,0,0,0.12); }
    .tooltip { font-family: ui-monospace, SFMono-Regular, Menlo, Monaco, Consolas, monospace; font-size: 12px; white-space: pre; }
    .ticker { font-family: ui-monospace, SFMono-Regular, Menlo, Monaco, Consolas, monospace; font-size: 12px; white-space: pre; max-height: 200px; overflow:auto; }
    table { width: 100%; border-collapse: collapse; font-size: 12px; }
    th, td { border-bottom: 1px solid var(--border); padding: 6px 8px; text-align: left; }
    th { opacity: 0.8; font-weight: 600; }
    .err { border: 1px solid rgba(248,81,73,0.55); background: rgba(248,81,73,0.08); border-radius: 10px; padding: 12px; }
    .err pre { margin: 0; white-space: pre-wrap; word-break: break-word; }
    .navOn { background: rgba(88,166,255,0.16); border-color: rgba(88,166,255,0.55); }
    .nowLayout { display: grid; gap: 12px; grid-template-columns: minmax(0, 1.7fr) minmax(240px, 0.7fr); align-items: start; }
    .flowSvg { width: 100%; height: auto; display: block; }
    .flowLine { stroke-dasharray: 7 9; animation: flowDash 0.9s linear infinite; }
    .priceBig { font-size: 28px; font-weight: 650; letter-spacing: -0.03em; }
    .priceRow { display: grid; gap: 14px; }
    @media (max-width: 800px) { .nowLayout { grid-template-columns: 1fr; } }
    @media (prefers-reduced-motion: reduce) { .flowLine { animation: none; } }
    @keyframes flowDash { to { stroke-dashoffset: -32; } }
    a { color: rgba(88,166,255,0.95); text-decoration: none; }
    a:hover { text-decoration: underline; }
  </style>
</head>
<body data-build="__BUILD__" data-mode="__MODE__">
  <header>
    <h1>Modular Energy Control</h1>
    <div class="status" id="status">loading…</div>
    <div class="build">build: __BUILD__</div>
  </header>

  <main>
    <div class="card">
      <div class="row" style="justify-content:space-between;">
        <div class="row">
          <a class="btn navlink" data-page="now" href="#/">Now</a>
          <a class="btn navlink" data-page="history" href="#/history">History</a>
        </div>
        <div class="row">
          <a class="btn" href="/classic">Classic UI</a>
          <details>
            <summary class="btn summaryBtn">UI details</summary>
            <div class="topMeta muted" style="font-size:12px;">
              <div>Mode: __MODE__</div>
              <div>DB: __DB_PATH__</div>
              <div>API: __API_UPSTREAM__</div>
              <div>React UI (no build step)</div>
              <div>
                To run this UI fully offline, place React UMD files in <code>ui_static/vendor/</code>.
                The page tries local vendor files first and falls back to CDN only if needed.
              </div>
            </div>
          </details>
        </div>
      </div>
    </div>

    <div id="root"></div>

    <div id="bootError" class="err" style="display:none;">
      <h2 style="font-size:13px; margin:0 0 8px; opacity:0.9;">UI error</h2>
      <pre id="bootErrorText"></pre>
    </div>

    <script>
      // Friendly boot error reporting (e.g. CDN blocked)
      function bootError(msg) {
        var box = document.getElementById('bootError');
        var pre = document.getElementById('bootErrorText');
        if (box && pre) { box.style.display = 'block'; pre.textContent = msg; }
        var st = document.getElementById('status');
        if (st) st.textContent = 'boot failed';
      }
      window.addEventListener('error', function(e) {
        bootError('error: ' + e.message + '\\n' + e.filename + ':' + e.lineno + ':' + e.colno);
      });
      window.addEventListener('unhandledrejection', function(e) {
        bootError('unhandledrejection: ' + String(e.reason));
      });
      function syncNav() {
        var page = ((location.hash || '').toLowerCase().indexOf('history') >= 0) ? 'history' : 'now';
        var links = document.querySelectorAll('.navlink');
        for (var i = 0; i < links.length; i++) {
          links[i].classList.toggle('navOn', links[i].getAttribute('data-page') === page);
        }
      }
      window.addEventListener('hashchange', syncNav);
      syncNav();
    </script>

    <script>
      // Load React/ReactDOM from local vendor files (preferred), then fall back to CDN if missing.
      (function() {
        var allowCDN = __CDN_FALLBACK__;

        function load(src, onload, onerror, crossorigin) {
          var s = document.createElement('script');
          s.src = src;
          if (crossorigin) s.crossOrigin = 'anonymous';
          s.onload = onload;
          s.onerror = onerror || function(){};
          document.head.appendChild(s);
        }

        function bootApp() {
          load('/react_app.js?v=__BUILD__', function(){}, function(){ bootError('failed to load /react_app.js'); });
        }

        function cdnOrDie() {
          if (!allowCDN) {
            bootError('React vendor files missing and CDN fallback disabled (set UI_REACT_CDN_FALLBACK=1)');
            return;
          }
          loadFromCDN();
        }

        function loadFromCDN() {
          load('https://unpkg.com/react@18/umd/react.production.min.js', function() {
            load('https://unpkg.com/react-dom@18/umd/react-dom.production.min.js', function() {
              bootApp();
            }, function() {
              bootError('failed to load ReactDOM from CDN');
            }, true);
          }, function() {
            bootError('failed to load React from CDN');
          }, true);
        }

        // Try local vendor first
        load('/vendor/react.production.min.js', function() {
          load('/vendor/react-dom.production.min.js', function() {
            bootApp();
          }, function() {
            cdnOrDie();
          });
        }, function() {
          cdnOrDie();
        });
      })();
    </script>
  </main>
</body>
</html>
"""


_REACT_APP_JS = r"""(function() {
  // React globals are loaded by the HTML loader (vendor first, CDN fallback).
  if (!window.React || !window.ReactDOM) {
    var st = document.getElementById('status');
    if (st) st.textContent = 'React not available (CDN blocked?)';
    return;
  }

  var e = React.createElement;
  var useEffect = React.useEffect;
  var useMemo = React.useMemo;
  var useRef = React.useRef;
  var useState = React.useState;

  function clamp(n, lo, hi) { return Math.max(lo, Math.min(hi, n)); }

  function get(obj, path, def) {
    try {
      var cur = obj;
      for (var i = 0; i < path.length; i++) {
        if (cur === null || cur === undefined) return def;
        cur = cur[path[i]];
      }
      return (cur === undefined) ? def : cur;
    } catch (_) { return def; }
  }

  function fmt(x, suf) {
    if (suf === undefined) suf = '';
    if (x === null || x === undefined) return '—';
    return String(x) + suf;
  }

  function tsLabel(ms) {
    if (!ms) return '—';
    try { return new Date(ms).toLocaleTimeString(); }
    catch (_) { return String(ms); }
  }

  function fetchJSON(url) {
    return fetch(url, { cache: 'no-store' }).then(function(r) {
      if (!r.ok) throw new Error(r.status + ' ' + r.statusText);
      return r.json();
    });
  }

  function buildPill(kind, text) {
    return e('span', { className: 'pill ' + kind }, text);
  }

  function uniqPush(arr, item, maxLen) {
    var out = arr.slice();
    out.unshift(item);
    if (out.length > maxLen) out.length = maxLen;
    return out;
  }

  function decimate(points, maxN) {
    if (!points || points.length <= maxN) return points;
    var step = points.length / maxN;
    var out = [];
    for (var i = 0; i < maxN; i++) {
      out.push(points[Math.floor(i * step)]);
    }
    return out;
  }

  function computeRange(seriesList) {
    var minY = Infinity, maxY = -Infinity;
    for (var s = 0; s < seriesList.length; s++) {
      var pts = seriesList[s].points;
      for (var i = 0; i < pts.length; i++) {
        var y = pts[i][1];
        if (y === null || y === undefined || isNaN(y)) continue;
        if (y < minY) minY = y;
        if (y > maxY) maxY = y;
      }
    }
    if (minY === Infinity) { minY = 0; maxY = 1; }
    if (minY === maxY) { minY -= 1; maxY += 1; }
    // Pad range slightly
    var pad = (maxY - minY) * 0.08;
    return { minY: minY - pad, maxY: maxY + pad };
  }

  function computeXRange(seriesList) {
    var minX = Infinity, maxX = -Infinity;
    for (var s = 0; s < seriesList.length; s++) {
      var pts = seriesList[s].points;
      for (var i = 0; i < pts.length; i++) {
        var x = pts[i][0];
        if (x === null || x === undefined || isNaN(x)) continue;
        if (x < minX) minX = x;
        if (x > maxX) maxX = x;
      }
    }
    if (minX === Infinity) { minX = 0; maxX = 1; }
    if (minX === maxX) { minX -= 1; maxX += 1; }
    return { minX: minX, maxX: maxX };
  }

function LineChart(props) {
    var title = props.title;
    var subtitle = props.subtitle;
    var series = props.series;
    var height = props.height || 220;
    var maxPoints = props.maxPoints || 600;
    var showZero = props.showZero || false;
    var yLines = props.yLines || []; // [{y,label,kind}]
    var yUnit = props.yUnit || '';
    var initialEnabled = props.initialEnabled || null;
    var markers = props.markers || []; // [{ts,label,kind}]

    var enabled0 = {};
    for (var i = 0; i < series.length; i++) enabled0[series[i].key] = true;
    if (initialEnabled) {
      for (var k in enabled0) enabled0[k] = !!initialEnabled[k];
    }

    var _a = useState(enabled0), enabled = _a[0], setEnabled = _a[1];
    var _b = useState(null), hoverTs = _b[0], setHoverTs = _b[1];

    var boxRef = useRef(null);

    function nearestPoint(points, targetTs) {
      if (!points || !points.length) return null;
      var lo = 0, hi = points.length - 1;
      while (lo < hi) {
        var mid = (lo + hi) >> 1;
        if (points[mid][0] < targetTs) lo = mid + 1;
        else hi = mid;
      }
      var idx = lo;
      if (idx > 0 && Math.abs(points[idx - 1][0] - targetTs) <= Math.abs(points[idx][0] - targetTs)) idx--;
      return points[idx];
    }

    var decimated = useMemo(function() {
      var out = [];
      for (var i = 0; i < series.length; i++) {
        var s = series[i];
        if (!enabled[s.key]) continue;
        out.push({ key: s.key, name: s.name, color: s.color, points: decimate(s.points, maxPoints), unit: s.unit, axis: s.axis, dash: s.dash });
      }
      return out;
    }, [series, enabled, maxPoints]);

    var leftList = useMemo(function() {
      var out = [];
      for (var i = 0; i < decimated.length; i++) {
        var ax = decimated[i].axis || 'left';
        if (ax !== 'right') out.push(decimated[i]);
      }
      return out;
    }, [decimated]);

    var rightList = useMemo(function() {
      var out = [];
      for (var i = 0; i < decimated.length; i++) {
        var ax = decimated[i].axis || 'left';
        if (ax === 'right') out.push(decimated[i]);
      }
      return out;
    }, [decimated]);

    var rangeLeft = useMemo(function() { return computeRange(leftList.length ? leftList : decimated); }, [leftList, decimated]);
    var rangeRight = useMemo(function() { return rightList.length ? computeRange(rightList) : null; }, [rightList]);
    var xRange = useMemo(function() { return computeXRange(decimated); }, [decimated]);

    function xOfTs(ts) {
      var den = (xRange.maxX - xRange.minX) || 1;
      var t = (ts - xRange.minX) / den;
      return clamp(t, 0, 1) * 1000.0;
    }

    function _rangeFor(axis) {
      if (axis === 'right' && rangeRight) return rangeRight;
      return rangeLeft;
    }

    function yOf(y, axis) {
      var r = _rangeFor(axis || 'left');
      var t = (y - r.minY) / (r.maxY - r.minY);
      t = 1.0 - t;
      return clamp(t, 0, 1) * (height - 20) + 10; // padding
    }

    function onMove(ev) {
      var el = boxRef.current;
      if (!el) return;
      var rect = el.getBoundingClientRect();
      var x = ev.clientX - rect.left;
      var w = rect.width || 1;
      var t = clamp(x / w, 0, 1);
      var targetTs = xRange.minX + t * (xRange.maxX - xRange.minX);
      if (!decimated.length || !decimated[0].points.length) { setHoverTs(null); return; }
      var anchor = nearestPoint(decimated[0].points, targetTs);
      setHoverTs(anchor ? anchor[0] : targetTs);
    }

    function onLeave() { setHoverTs(null); }

    var paths = [];
    for (var s = 0; s < decimated.length; s++) {
      var pts = decimated[s].points;
      var p = '';
      for (var i = 0; i < pts.length; i++) {
        var x = xOfTs(pts[i][0]);
        var y = yOf(pts[i][1], decimated[s].axis);
        p += (i === 0 ? 'M' : 'L') + x.toFixed(1) + ',' + y.toFixed(1);
      }
      paths.push(e('path', {
        key: decimated[s].key,
        d: p,
        fill: 'none',
        stroke: decimated[s].color || 'rgba(255,255,255,0.55)',
        strokeWidth: 2,
        strokeDasharray: decimated[s].dash || null,
        vectorEffect: 'non-scaling-stroke'
      }));
    }

    var zeroLine = null;
    if (showZero && rangeLeft.minY < 0 && rangeLeft.maxY > 0) {
      var zy = yOf(0, 'left');
      zeroLine = e('line', { x1: 0, y1: zy, x2: 1000, y2: zy, stroke: 'rgba(255,255,255,0.18)', strokeWidth: 1, vectorEffect: 'non-scaling-stroke' });
    }

    var yLineEls = [];
    for (var j = 0; j < yLines.length; j++) {
      var yl = yLines[j];
      if (yl.y === null || yl.y === undefined || isNaN(yl.y)) continue;
      if (yl.y < rangeLeft.minY || yl.y > rangeLeft.maxY) continue;
      var ly = yOf(yl.y, 'left');
      var col = (yl.kind === 'bad') ? 'rgba(248,81,73,0.60)' : (yl.kind === 'warn') ? 'rgba(245,159,0,0.55)' : 'rgba(255,255,255,0.22)';
      yLineEls.push(e('line', { key: 'yl_' + j, x1: 0, y1: ly, x2: 1000, y2: ly, stroke: col, strokeWidth: 1, vectorEffect: 'non-scaling-stroke' }));
      if (yl.label) {
        yLineEls.push(e('text', { key: 'yl_t_' + j, x: 6, y: clamp(ly - 4, 12, height - 6), fill: col, fontSize: 11 }, yl.label));
      }
    }

    var markerEls = [];
    if (markers && markers.length) {
      for (var m = 0; m < markers.length; m++) {
        var mk = markers[m];
        if (!mk || mk.ts === null || mk.ts === undefined || isNaN(mk.ts)) continue;
        if (mk.ts < xRange.minX || mk.ts > xRange.maxX) continue;
        var mx = xOfTs(mk.ts);
        var mcol = (mk.kind === 'bad') ? 'rgba(248,81,73,0.65)' : (mk.kind === 'warn') ? 'rgba(245,159,0,0.55)' : 'rgba(63,185,80,0.55)';
        var titleText = tsLabel(mk.ts) + '  ' + String(mk.label || 'event');
        markerEls.push(
          e('line', { key: 'm_' + m, x1: mx, y1: 0, x2: mx, y2: height, stroke: mcol, strokeWidth: 1, vectorEffect: 'non-scaling-stroke' },
            e('title', null, titleText)
          )
        );
        markerEls.push(
          e('circle', { key: 'mc_' + m, cx: mx, cy: 10, r: 2.2, fill: mcol, stroke: 'rgba(0,0,0,0.0)' },
            e('title', null, titleText)
          )
        );
      }
    }

    var hoverLine = null;
    var tooltip = null;
    if (hoverTs !== null && decimated.length) {
      var hx = xOfTs(hoverTs);
      hoverLine = e('line', { x1: hx, y1: 0, x2: hx, y2: height, stroke: 'rgba(255,255,255,0.20)', strokeWidth: 1, vectorEffect: 'non-scaling-stroke' });

      var lines = [tsLabel(hoverTs)];
      for (var s2 = 0; s2 < decimated.length; s2++) {
        var np = nearestPoint(decimated[s2].points, hoverTs);
        var val = np ? np[1] : null;
        lines.push(decimated[s2].name + ': ' + fmt(val, decimated[s2].unit || yUnit));
      }

      // include any markers at (roughly) this timestamp
      if (markers && markers.length) {
        var near = [];
        for (var mm = 0; mm < markers.length; mm++) {
          var mk2 = markers[mm];
          if (!mk2 || mk2.ts === null || mk2.ts === undefined) continue;
          if (Math.abs(mk2.ts - hoverTs) <= 1500) near.push(String(mk2.label || 'event'));
        }
        if (near.length) lines.push('events: ' + near.slice(0, 3).join(' | ') + (near.length > 3 ? '…' : ''));
      }

      tooltip = e('div', { className: 'tooltip muted' }, lines.join('\n'));
    }

    var legendItems = [];
    for (var s3 = 0; s3 < series.length; s3++) {
      (function(sx) {
        legendItems.push(
          e('label', { key: sx.key },
            e('input', {
              type: 'checkbox',
              checked: !!enabled[sx.key],
              onChange: function(ev) {
                var next = Object.assign({}, enabled);
                next[sx.key] = !!ev.target.checked;
                setEnabled(next);
              }
            }),
            e('span', { className: 'sw', style: { background: sx.color || 'rgba(255,255,255,0.35)' } }),
            e('span', null, sx.name)
          )
        );
      })(series[s3]);
    }

    return e('div', { className: 'card chartWrap' },
      e('div', { className: 'chartHead' },
        e('h2', null, title),
        subtitle ? e('span', { className: 'muted', style: { fontSize: '12px' } }, subtitle) : null
      ),
      e('div', { className: 'legend' }, legendItems),
      e('div', null,
        e('svg', {
          ref: boxRef,
          className: 'svgBox',
          viewBox: '0 0 1000 ' + String(height),
          preserveAspectRatio: 'none',
          onMouseMove: onMove,
          onMouseLeave: onLeave
        },
          e('g', null,
            zeroLine,
            yLineEls,
            markerEls,
            paths,
            hoverLine
          )
        )
      ),
      tooltip ? e('div', null, tooltip) : null
    );
  }

function EventTable(props) {
    var events = props.events || [];
    return e('div', { className: 'card' },
      e('h2', null, 'Recent events (debug)'),
      e('div', { className: 'muted', style: { fontSize: '12px', marginBottom: '8px' } }, 'Oldest → newest (limited).'),
      e('table', null,
        e('thead', null,
          e('tr', null,
            e('th', null, 'id'),
            e('th', null, 'ts_local'),
            e('th', null, 'feedIn'),
            e('th', null, 'export_costs'),
            e('th', null, 'want_pct'),
            e('th', null, 'reason')
          )
        ),
        e('tbody', null,
          events.slice(-200).map(function(ev) {
            var d = ev.data || {};
            var amber = get(d, ['sources','amber'], {}) || {};
            var dec = get(d, ['decision'], {}) || {};
            return e('tr', { key: ev.id },
              e('td', null, fmt(ev.id)),
              e('td', null, fmt(ev.ts_local)),
              e('td', null, fmt(amber.feedin_c, 'c')),
              e('td', null, String(!!dec.export_costs)),
              e('td', null, fmt(dec.want_pct, '%')),
              e('td', null, String(dec.reason || '').slice(0, 120))
            );
          })
        )
      )
    );
  }

  function numOrNull(x) {
    var n = Number(x);
    return isFinite(n) ? n : null;
  }

  function fmtPower(w) {
    var n = numOrNull(w);
    if (n === null) return '—';
    var a = Math.abs(n);
    if (a >= 1000) return (a / 1000).toFixed(2) + ' kW';
    return Math.round(a) + ' W';
  }

  function fmtCents(x) {
    var n = numOrNull(x);
    if (n === null) return '—';
    var sign = n > 0 ? '+' : '';
    return sign + n.toFixed(1) + ' c';
  }



  function firstModule(group) {
    if (!group || typeof group !== 'object') return null;
    var keys = Object.keys(group);
    for (var i = 0; i < keys.length; i++) {
      var item = group[keys[i]];
      if (item && typeof item === 'object') return item;
    }
    return null;
  }

  function readSite(ev) {
    var d = (ev && ev.data) || {};
    var src = d.sources || {};
    var amber = src.amber || {};
    var alpha = src.alpha || {};
    var gw = src.goodwe || {};
    var dec = d.decision || {};
    var meta = dec.metadata || {};
    var bat = firstModule(get(d, ['modules', 'batteries'], null));
    var metrics = (bat && bat.metrics) || {};
    var solar = numOrNull(metrics.ppv_w);
    var inverterW = numOrNull(gw.gen_w);
    if (solar === null) solar = inverterW;
    var load = numOrNull(alpha.pload_w);
    var pbat = numOrNull(alpha.pbat_w);
    var pgrid = numOrNull(alpha.pgrid_w);
    var gridFlipped = false;
    if (solar !== null && load !== null && pbat !== null && pgrid !== null) {
      var expectedExport = solar - load - pbat;
      var reportedExport = -pgrid;
      if (Math.abs(expectedExport) >= 40 && Math.abs(reportedExport - expectedExport) > (Math.abs(-reportedExport - expectedExport) + 50)) {
        pgrid = -pgrid;
        gridFlipped = true;
      }
    }
    var gridImport = 0;
    var gridExport = 0;
    if (pgrid !== null) {
      if (pgrid >= 0) gridImport = pgrid;
      else gridExport = -pgrid;
    }
    var charge = 0;
    var discharge = 0;
    if (pbat !== null) {
      if (pbat >= 0) charge = pbat;
      else discharge = -pbat;
    }
    var exportCosts = dec.export_costs;
    if (exportCosts === undefined || exportCosts === null) exportCosts = meta.export_costs;
    return {
      solar: solar,
      inverterW: inverterW,
      load: load,
      charge: charge,
      discharge: discharge,
      soc: numOrNull(alpha.soc_pct),
      battState: alpha.batt_state || null,
      gridImport: pgrid === null ? null : gridImport,
      gridExport: pgrid === null ? null : gridExport,
      gridFlipped: gridFlipped,
      importC: numOrNull(amber.import_c),
      feedC: numOrNull(amber.feedin_c),
      amberState: amber.state || null,
      exportCosts: !!exportCosts,
      threshold: numOrNull(dec.export_price_threshold_c_per_kwh),
      tsLocal: ev ? ev.ts_local : null,
      tsEpoch: ev ? numOrNull(ev.ts_epoch_ms) : null,
      amberState: amber.state || null,
      amberAge: numOrNull(amber.age_s),
      alphaOk: alpha.ok,
      alphaAge: numOrNull(alpha.age_s),
      hasReading: !!(ev && (solar !== null || load !== null || pgrid !== null))
    };
  }

  function flowLink(x1, y1, x2, y2, watts, intoSecond, color, labelDx, labelDy) {
    var active = numOrNull(watts) !== null && Math.abs(Number(watts)) >= 40;
    var d = intoSecond
      ? ('M ' + x1 + ' ' + y1 + ' L ' + x2 + ' ' + y2)
      : ('M ' + x2 + ' ' + y2 + ' L ' + x1 + ' ' + y1);
    return e('g', null,
      e('path', {
        d: d,
        fill: 'none',
        stroke: active ? color : 'rgba(230,237,243,0.22)',
        strokeWidth: active ? 4 : 2,
        strokeLinecap: 'round',
        className: active ? 'flowLine' : null,
        markerEnd: active ? 'url(#flowArrow)' : null
      }),
      e('text', {
        x: (x1 + x2) / 2 + labelDx,
        y: (y1 + y2) / 2 + labelDy,
        textAnchor: 'middle',
        fill: '#e6edf3',
        fontSize: 13,
        fontWeight: 650
      }, fmtPower(watts))
    );
  }

  function flowNode(x, y, w, h, title, value, sub, color) {
    return e('g', null,
      e('rect', { x: x, y: y, width: w, height: h, rx: 16, fill: '#0b1220', stroke: color, strokeWidth: 2 }),
      e('text', { x: x + w / 2, y: y + 28, textAnchor: 'middle', fill: color, fontSize: 13, fontWeight: 650 }, title),
      e('text', { x: x + w / 2, y: y + 58, textAnchor: 'middle', fill: '#e6edf3', fontSize: 22, fontWeight: 650 }, value),
      e('text', { x: x + w / 2, y: y + 82, textAnchor: 'middle', fill: 'rgba(230,237,243,0.72)', fontSize: 13 }, sub || '')
    );
  }

  function PowerFlow(props) {
    var site = props.site;
    var solarW = site.solar || 0;
    var importing = (site.gridImport || 0) >= (site.gridExport || 0);
    var gridW = importing ? (site.gridImport || 0) : (site.gridExport || 0);
    var charging = (site.charge || 0) >= (site.discharge || 0);
    var battW = charging ? (site.charge || 0) : (site.discharge || 0);
    var feedShown = site.feedC;
    var gridColor = importing ? '#f85149' : ((feedShown !== null && feedShown < 0) ? '#f59f00' : '#3fb950');
    var battColor = charging ? '#3fb950' : '#f59f00';
    var socText = site.soc === null ? 'battery' : (Math.round(site.soc) + '%');
    var battSub = (charging ? 'charging' : 'discharging') + ' · ' + socText;
    if (battW < 40) battSub = 'idle · ' + socText;
    var gridSub = importing ? 'importing' : 'exporting';
    if (gridW < 40) gridSub = 'idle';
    var solarSub = 'from the roof';
    if (site.inverterW !== null && site.solar !== null && Math.abs(site.inverterW - site.solar) >= 150) {
      solarSub = 'inverter ' + fmtPower(site.inverterW);
    }
    return e('svg', { className: 'flowSvg', viewBox: '0 0 760 340', role: 'img', 'aria-label': 'Live power flow' },
      e('defs', null,
        e('marker', { id: 'flowArrow', markerWidth: 8, markerHeight: 8, refX: 6, refY: 3, orient: 'auto' },
          e('path', { d: 'M0,0 L7,3 L0,6 Z', fill: '#e6edf3' })
        )
      ),
      flowLink(380, 124, 380, 196, solarW, true, '#e3b341', 46, 4),
      flowLink(224, 255, 280, 255, gridW, importing, gridColor, 0, -14),
      flowLink(480, 255, 536, 255, battW, charging, battColor, 0, -14),
      flowNode(280, 16, 200, 108, 'Solar', fmtPower(site.solar), solarSub, '#e3b341'),
      flowNode(24, 196, 200, 112, 'Grid', fmtPower(gridW), gridSub, gridColor),
      flowNode(280, 196, 200, 112, 'Home', fmtPower(site.load), 'house load', '#8fb8ff'),
      flowNode(536, 196, 200, 112, 'Battery', fmtPower(battW), battSub, battColor)
    );
  }

  function freshness(site, nowMs) {
    if (!site || !site.tsEpoch) return { kind: 'bad', text: 'Stale' };
    var eventAge = Math.max(0, (nowMs - site.tsEpoch) / 1000);
    if (eventAge > 20) return { kind: 'bad', text: 'Stale · ' + Math.round(eventAge) + 's' };
    if (site.amberState && site.amberState !== 'ok') return { kind: 'bad', text: 'Stale · prices' };
    if (site.alphaOk === false) return { kind: 'bad', text: 'Stale · house' };
    if (site.alphaAge !== null && site.alphaAge > 90) return { kind: 'bad', text: 'Stale · house ' + Math.round(site.alphaAge) + 's' };
    return { kind: 'ok', text: 'Live' };
  }

  function LiveNow() {
    var _a = useState(null), latest = _a[0], setLatest = _a[1];
    var _b = useState(null), err = _b[0], setErr = _b[1];
    var _now = useState(Date.now()), nowMs = _now[0], setNowMs = _now[1];
    var esRef = useRef(null);
    var lastIdRef = useRef(0);

    useEffect(function() {
      var t = setInterval(function() { setNowMs(Date.now()); }, 1000);
      return function() { try { clearInterval(t); } catch (_) {} };
    }, []);

    function setHeaderStatus(text) {
      var st = document.getElementById('status');
      if (st) st.textContent = text;
    }

    useEffect(function() {
      var closed = false;
      function connect() {
        if (closed) return;
        if (esRef.current) {
          try { esRef.current.close(); } catch (_) {}
          esRef.current = null;
        }
        var es;
        try { es = new EventSource('/api/sse/events?after_id=' + String(lastIdRef.current || 0)); }
        catch (e2) { setErr(String(e2)); return; }
        esRef.current = es;
        es.addEventListener('event', function(msg) {
          try {
            var ev = JSON.parse(msg.data);
            if (ev && ev.id) lastIdRef.current = Math.max(lastIdRef.current, ev.id);
            setLatest(ev);
            setHeaderStatus('live');
          } catch (e3) {
            setErr('SSE parse error: ' + e3);
          }
        });
        es.onerror = function() {
          setHeaderStatus('reconnecting…');
          try { es.close(); } catch (_) {}
          esRef.current = null;
          setTimeout(connect, 2000);
        };
      }
      setHeaderStatus('loading latest…');
      fetchJSON('/api/events/latest').then(function(lat) {
        if (closed) return;
        setLatest(lat);
        lastIdRef.current = (lat && lat.id) || 0;
        setHeaderStatus('live');
        connect();
      }).catch(function(e2) {
        if (closed) return;
        setErr(String(e2));
        setHeaderStatus('api failed');
      });
      return function() {
        closed = true;
        if (esRef.current) { try { esRef.current.close(); } catch (_) {} esRef.current = null; }
      };
    }, []);

    var site = readSite(latest);
    var fresh = freshness(site, nowMs);
    var feedShown = site.feedC;
    var feedColor = feedShown === null ? 'var(--text)' : (feedShown < 0 ? 'var(--bad)' : 'var(--ok)');
    var mode = site.exportCosts ? 'Holding export near zero' : 'Export allowed';
    var modeKind = site.exportCosts ? 'warn' : 'ok';
    return e('div', null,
      err ? e('div', { className: 'err' }, e('pre', null, String(err))) : null,
      e('div', { className: 'nowLayout' },
        e('div', { className: 'card' },
          e('div', { className: 'chartHead' },
            e('h2', null, 'Power now'),
            e('span', { className: 'row' },
              buildPill(fresh.kind, fresh.text),
              e('span', { className: 'muted', style: { fontSize: '12px' } }, site.tsLocal ? String(site.tsLocal).replace('T', ' ').slice(0, 19) : 'waiting for a reading')
            )
          ),
          site.hasReading ? e(PowerFlow, { site: site }) : e('div', { className: 'muted' }, 'No power reading yet.'),
          site.gridFlipped ? e('div', { className: 'muted', style: { fontSize: '12px', marginTop: '8px' } }, 'Grid direction follows the solar, house, and battery balance.') : null
        ),
        e('div', { className: 'card' },
          e('h2', null, 'Prices'),
          e('div', { className: 'priceRow' },
            e('div', null,
              e('div', { className: 'muted' }, 'Cost of power'),
              e('div', { className: 'priceBig' }, fmtCents(site.importC))
            ),
            e('div', null,
              e('div', { className: 'muted' }, 'Paid for export'),
              e('div', { className: 'priceBig', style: { color: feedColor } }, fmtCents(feedShown))
            ),
            e('div', { className: 'row' }, buildPill(modeKind, mode)),
            e('div', { className: 'muted', style: { fontSize: '12px' } },
              'Stops exporting at or below ' + (site.threshold === null ? '—' : (site.threshold.toFixed(1) + ' c/kWh paid'))
            ),
            e('a', { className: 'btn', href: '#/history', style: { width: 'fit-content' } }, 'History')
          )
        )
      )
    );
  }

  // One stacked day, the way Tesla and Home Assistant show it.
  // The lower shape is solar, split by where it went. The house's other sources sit on top.
  var STORY_BANDS = [
    { key: 'solarToHouse', name: 'Solar used at home', color: '#ffd43b', optional: false },
    { key: 'solarToBattery', name: 'Solar into the battery', color: '#22b8cf', optional: false },
    { key: 'solarToGrid', name: 'Solar sold', color: '#51cf66', optional: false },
    { key: 'batteryToHouse', name: 'House from the battery', color: '#ff922b', optional: false },
    { key: 'gridToHouse', name: 'House from the grid', color: '#ff6b6b', optional: false },
    { key: 'gridToBattery', name: 'Grid into the battery', color: '#748ffc', optional: true },
    { key: 'batteryToGrid', name: 'Battery sold', color: '#e599f7', optional: true }
  ];

  function allocateFlows(solar, load, charge, discharge) {
    var S = Math.max(0, solar);
    var H = Math.max(0, load);
    var C = Math.max(0, charge);
    var D = Math.max(0, discharge);
    var solarToHouse = Math.min(S, H);
    var solarLeft = S - solarToHouse;
    var houseLeft = H - solarToHouse;
    var solarToBattery = Math.min(solarLeft, C);
    solarLeft -= solarToBattery;
    var gridToBattery = Math.max(0, C - solarToBattery);
    var solarToGrid = solarLeft;
    var batteryToHouse = Math.min(D, houseLeft);
    houseLeft -= batteryToHouse;
    var batteryToGrid = Math.max(0, D - batteryToHouse);
    var gridToHouse = houseLeft;
    return {
      solarToHouse: solarToHouse,
      solarToBattery: solarToBattery,
      solarToGrid: solarToGrid,
      batteryToHouse: batteryToHouse,
      gridToHouse: gridToHouse,
      gridToBattery: gridToBattery,
      batteryToGrid: batteryToGrid
    };
  }

  function fmtKwh(kwh) {
    if (kwh === null || kwh === undefined || !isFinite(kwh)) return '—';
    var a = Math.abs(kwh);
    if (a < 0.05) return Math.round(a * 1000) + ' Wh';
    return a.toFixed(2) + ' kWh';
  }

  function fmtEnergy(kwh) {
    if (!isFinite(kwh) || Math.abs(kwh) < 0.001) return 'nothing';
    return fmtKwh(kwh);
  }

  function fmtDollarsFromCents(cents) {
    if (cents === null || cents === undefined || !isFinite(cents)) return '—';
    var sign = cents < -0.5 ? '-' : '';
    return sign + '$' + (Math.abs(cents) / 100).toFixed(2);
  }

  function fmtAxisW(w) {
    var n = Math.abs(Number(w) || 0);
    if (n >= 1000) {
      var kw = n / 1000;
      return (kw >= 10 ? kw.toFixed(0) : kw.toFixed(1)) + ' kW';
    }
    return Math.round(n) + ' W';
  }

  function fmtDuration(ms) {
    if (!isFinite(ms) || ms < 0) return '—';
    var mins = Math.round(ms / 60000);
    if (mins < 1) return 'under a minute';
    if (mins < 60) return mins + ' min';
    var h = Math.floor(mins / 60);
    var m = mins % 60;
    if (!m) return h + 'h';
    return h + 'h ' + m + 'm';
  }

  // A day runs from 5:00am to the next 5:00am. Offset 0 is today, up to now.
  // Before 5:00am, today has not started, so offset 0 is the day still in progress.
  function dayWindow(nowMs, offset) {
    var off = offset || 0;
    var d = new Date(nowMs);
    var start = new Date(d.getFullYear(), d.getMonth(), d.getDate(), 5, 0, 0, 0).getTime();
    if (nowMs < start) start -= 24 * 3600 * 1000;
    start -= off * 24 * 3600 * 1000;
    var end = off ? (start + 24 * 3600 * 1000) : (nowMs + 1000);
    return { start: start, end: end };
  }

  function dayWindowLabel(nowMs, offset) {
    var w = dayWindow(nowMs, offset);
    var d = new Date(w.start);
    var months = ['Jan', 'Feb', 'Mar', 'Apr', 'May', 'Jun', 'Jul', 'Aug', 'Sep', 'Oct', 'Nov', 'Dec'];
    var text = d.getDate() + ' ' + months[d.getMonth()];
    if (!offset) return 'Today from 5:00am';
    if (offset === 1) return 'Yesterday, ' + text;
    return text + ' from 5:00am';
  }

  function rangeSinceMs(range, nowMs, offset) {
    if (range === 'day') return dayWindow(nowMs, offset).start;
    var hrs = 0.25;
    if (range === '24h') hrs = 24;
    else if (range === '6h') hrs = 6;
    else if (range === '1h') hrs = 1;
    return nowMs - hrs * 3600 * 1000;
  }

  function axisTime(ms, span) {
    try {
      var d = new Date(ms);
      var h = d.getHours();
      var ap = h >= 12 ? 'pm' : 'am';
      var hr = h % 12;
      if (!hr) hr = 12;
      if (span >= 18 * 3600 * 1000) return String(hr) + ap;
      var mm = d.getMinutes();
      return String(hr) + ':' + (mm < 10 ? '0' : '') + mm + ap;
    } catch (_) { return ''; }
  }

  function storySample(ev) {
    var site = readSite(ev);
    if (!site || !site.tsEpoch) return null;
    if (site.solar === null || site.load === null) return null;
    if (site.gridImport === null || site.gridExport === null) return null;
    var charge = site.charge || 0;
    var discharge = site.discharge || 0;
    return {
      ts: site.tsEpoch,
      solar: Math.max(0, site.solar),
      house: Math.max(0, site.load),
      boughtW: site.gridImport,
      soldW: site.gridExport,
      charge: charge,
      discharge: discharge,
      importC: site.importC,
      feedC: site.feedC,
      exportCosts: !!site.exportCosts,
      soc: site.soc,
      flows: allocateFlows(site.solar, site.load, charge, discharge)
    };
  }

  function trapKwh(w0, w1, hours) {
    return (w0 + w1) / 2 * hours / 1000;
  }

  function buildPowerStory(events) {
    var samples = [];
    for (var i = 0; i < events.length; i++) {
      var sample = storySample(events[i]);
      if (sample) samples.push(sample);
    }
    samples.sort(function(a, b) { return a.ts - b.ts; });
    var empty = { buckets: [], maxY: 1000, totals: null };
    if (samples.length < 2) return empty;

    var keys = [];
    for (var b = 0; b < STORY_BANDS.length; b++) keys.push(STORY_BANDS[b].key);
    var totals = {
      solar: 0, house: 0, bought: 0, sold: 0, charge: 0, discharge: 0,
      costCents: 0, earnCents: 0, holdMs: 0, band: {}, soc0: null, soc1: null
    };
    for (var k = 0; k < keys.length; k++) totals.band[keys[k]] = 0;
    var GAP = 10 * 60 * 1000;

    for (var i = 1; i < samples.length; i++) {
      var left = samples[i - 1];
      var right = samples[i];
      var dt = right.ts - left.ts;
      if (!(dt > 0) || dt > GAP) continue;
      var hours = dt / 3600000;
      totals.solar += trapKwh(left.solar, right.solar, hours);
      totals.house += trapKwh(left.house, right.house, hours);
      totals.bought += trapKwh(left.boughtW, right.boughtW, hours);
      totals.sold += trapKwh(left.soldW, right.soldW, hours);
      totals.charge += trapKwh(left.charge, right.charge, hours);
      totals.discharge += trapKwh(left.discharge, right.discharge, hours);
      for (var k = 0; k < keys.length; k++) {
        var key = keys[k];
        totals.band[key] += trapKwh(left.flows[key], right.flows[key], hours);
      }
      var impC = (left.importC !== null && right.importC !== null) ? (left.importC + right.importC) / 2 : (right.importC !== null ? right.importC : left.importC);
      var feedC = (left.feedC !== null && right.feedC !== null) ? (left.feedC + right.feedC) / 2 : (right.feedC !== null ? right.feedC : left.feedC);
      if (impC !== null) totals.costCents += trapKwh(left.boughtW, right.boughtW, hours) * impC;
      if (feedC !== null) totals.earnCents += trapKwh(left.soldW, right.soldW, hours) * feedC;
      if (left.exportCosts) totals.holdMs += dt;
      if (totals.soc0 === null && left.soc !== null) totals.soc0 = left.soc;
      if (right.soc !== null) totals.soc1 = right.soc;
    }
    if (totals.soc0 === null) {
      for (var s = 0; s < samples.length; s++) if (samples[s].soc !== null) { totals.soc0 = samples[s].soc; break; }
    }
    if (totals.soc1 === null) {
      for (var s2 = samples.length - 1; s2 >= 0; s2--) if (samples[s2].soc !== null) { totals.soc1 = samples[s2].soc; break; }
    }

    var t0 = samples[0].ts;
    var t1 = samples[samples.length - 1].ts;
    totals.t0 = t0;
    totals.t1 = t1;
    var span = Math.max(1, t1 - t0);
    var N = 320;
    var width = span / N;
    var buckets = [];
    for (var n = 0; n < N; n++) {
      var row = { t: t0 + (n + 0.5) * width, n: 0, v: {}, socSum: 0, socN: 0, soc: null };
      for (var k2 = 0; k2 < keys.length; k2++) row.v[keys[k2]] = 0;
      buckets.push(row);
    }
    for (var j = 0; j < samples.length; j++) {
      var item = samples[j];
      var idx = Math.floor((item.ts - t0) / width);
      if (idx < 0) idx = 0;
      if (idx >= N) idx = N - 1;
      var bucket = buckets[idx];
      bucket.n += 1;
      for (var k3 = 0; k3 < keys.length; k3++) bucket.v[keys[k3]] += item.flows[keys[k3]];
      if (item.soc !== null) {
        bucket.socSum += item.soc;
        bucket.socN += 1;
      }
    }
    var maxY = 0;
    for (var q = 0; q < buckets.length; q++) {
      var got = buckets[q];
      if (!got.n) continue;
      var sum = 0;
      for (var k4 = 0; k4 < keys.length; k4++) {
        got.v[keys[k4]] /= got.n;
        sum += got.v[keys[k4]];
      }
      if (got.socN) got.soc = got.socSum / got.socN;
      if (sum > maxY) maxY = sum;
    }
    if (!(maxY > 0)) maxY = 1000;
    return { buckets: buckets, maxY: maxY * 1.08, totals: totals };
  }

  function storyAreaPath(buckets, bandIndex, xOf, yOf) {
    var GAP = 10 * 60 * 1000;
    var d = '';
    var run = [];
    function flush() {
      if (!run.length) return;
      var seq = run;
      if (run.length === 1) {
        var only = run[0];
        var half = 60 * 1000;
        seq = [{ t: only.t - half, v: only.v }, only, { t: only.t + half, v: only.v }];
      }
      var top = [];
      var bot = [];
      for (var i = 0; i < seq.length; i++) {
        var row = seq[i];
        var base = 0;
        for (var k = 0; k < bandIndex; k++) base += row.v[STORY_BANDS[k].key] || 0;
        var val = row.v[STORY_BANDS[bandIndex].key] || 0;
        top.push([xOf(row.t), yOf(base + val)]);
        bot.push([xOf(row.t), yOf(base)]);
      }
      var p = 'M ' + top[0][0].toFixed(1) + ' ' + top[0][1].toFixed(1);
      for (var t = 1; t < top.length; t++) p += ' L ' + top[t][0].toFixed(1) + ' ' + top[t][1].toFixed(1);
      for (var b = bot.length - 1; b >= 0; b--) p += ' L ' + bot[b][0].toFixed(1) + ' ' + bot[b][1].toFixed(1);
      d += p + ' Z ';
      run = [];
    }
    for (var i = 0; i < buckets.length; i++) {
      if (!buckets[i].n) continue;
      if (run.length && buckets[i].t - run[run.length - 1].t > GAP) flush();
      run.push(buckets[i]);
    }
    flush();
    return d;
  }

  function storySocPath(buckets, xOf, yPct) {
    var GAP = 10 * 60 * 1000;
    var d = '';
    var run = [];
    function flush() {
      if (!run.length) return;
      var p = 'M ' + xOf(run[0].t).toFixed(1) + ' ' + yPct(run[0].soc).toFixed(1);
      for (var i = 1; i < run.length; i++) p += ' L ' + xOf(run[i].t).toFixed(1) + ' ' + yPct(run[i].soc).toFixed(1);
      d += p + ' ';
      run = [];
    }
    for (var i = 0; i < buckets.length; i++) {
      if (!buckets[i].n || buckets[i].soc === null || buckets[i].soc === undefined) continue;
      if (run.length && buckets[i].t - run[run.length - 1].t > GAP) flush();
      run.push(buckets[i]);
    }
    flush();
    return d;
  }

  function storyLines(totals) {
    var lines = [];
    lines.push('The roof made ' + fmtEnergy(totals.solar) + '. The house used ' + fmtEnergy(totals.house) + '.');
    var buy = 'Bought ' + fmtEnergy(totals.bought);
    if (totals.bought >= 0.001) {
      if (totals.costCents < -0.5) buy += ', and you were paid ' + fmtDollarsFromCents(-totals.costCents) + ' to take it';
      else buy += ' for ' + fmtDollarsFromCents(totals.costCents);
      buy += ' (' + (totals.costCents / totals.bought).toFixed(1) + ' c/kWh).';
    } else {
      buy += '.';
    }
    var sell = 'Sold ' + fmtEnergy(totals.sold);
    if (totals.sold >= 0.001) {
      if (totals.earnCents < -0.5) sell += ', which cost ' + fmtDollarsFromCents(-totals.earnCents);
      else sell += ' for ' + fmtDollarsFromCents(totals.earnCents);
      sell += ' (' + (totals.earnCents / totals.sold).toFixed(1) + ' c/kWh).';
    } else {
      sell += '.';
    }
    lines.push(buy + ' ' + sell);
    var bat = 'The battery took in ' + fmtEnergy(totals.charge) + ' and gave back ' + fmtEnergy(totals.discharge) + '.';
    if (totals.soc0 !== null && totals.soc1 !== null) {
      bat += ' Level went from ' + Math.round(totals.soc0) + '% to ' + Math.round(totals.soc1) + '%.';
    }
    lines.push(bat);
    if (totals.holdMs >= 60000) lines.push('Export was held for ' + fmtDuration(totals.holdMs) + ' of this range.');
    return lines;
  }

  function PowerStory(props) {
    var story = props.story || { buckets: [], maxY: 1000, totals: null };
    var _h = useState(null), hover = _h[0], setHover = _h[1];
    var buckets = story.buckets || [];
    var totals = story.totals;
    var maxY = story.maxY || 1000;
    var VW = 800, VH = 300, PL = 56, PR = 42, PT = 14, PB = 28;
    var plotW = VW - PL - PR;
    var plotH = VH - PT - PB;
    var t0 = totals ? totals.t0 : 0;
    var t1 = totals ? totals.t1 : 1;
    var span = Math.max(1, t1 - t0);

    function xOf(ts) { return PL + ((ts - t0) / span) * plotW; }
    function yOf(w) { return PT + (1 - (w / maxY)) * plotH; }

    function yPct(pct) {
      var u = Math.max(0, Math.min(100, Number(pct) || 0)) / 100;
      return PT + (1 - u) * plotH;
    }

    var paths = useMemo(function() {
      if (!buckets.length || !totals) return [];
      var out = [];
      for (var bi = 0; bi < STORY_BANDS.length; bi++) out.push(storyAreaPath(buckets, bi, xOf, yOf));
      return out;
    }, [buckets, totals, maxY]);

    var socPath = useMemo(function() {
      if (!buckets.length) return '';
      return storySocPath(buckets, xOf, yPct);
    }, [buckets, totals]);

    if (!totals) {
      return e('div', { className: 'card' },
        e('h2', null, 'Where the power went'),
        e('div', { className: 'muted' }, 'Not enough history in this range yet.')
      );
    }

    function focusIndex() {
      if (hover !== null && hover >= 0 && hover < buckets.length && buckets[hover].n) return hover;
      for (var i = buckets.length - 1; i >= 0; i--) if (buckets[i].n) return i;
      return -1;
    }

    function pickIndex(clientX, svg) {
      var rect = svg.getBoundingClientRect();
      if (!rect.width) return;
      var x = (clientX - rect.left) / rect.width * VW;
      var ts = t0 + ((x - PL) / plotW) * span;
      var best = -1;
      var bestD = Infinity;
      for (var i = 0; i < buckets.length; i++) {
        if (!buckets[i].n) continue;
        var dist = Math.abs(buckets[i].t - ts);
        if (dist < bestD) { bestD = dist; best = i; }
      }
      setHover(best);
    }

    var fi = focusIndex();
    var focus = fi >= 0 ? buckets[fi] : null;
    var detail = '—';
    if (focus) {
      var solarW = (focus.v.solarToHouse || 0) + (focus.v.solarToBattery || 0) + (focus.v.solarToGrid || 0);
      var houseW = (focus.v.solarToHouse || 0) + (focus.v.batteryToHouse || 0) + (focus.v.gridToHouse || 0);
      var parts = [];
      for (var i = 0; i < STORY_BANDS.length; i++) {
        var watts = focus.v[STORY_BANDS[i].key] || 0;
        if (watts >= 30) parts.push(STORY_BANDS[i].name + ' ' + fmtPower(watts));
      }
      var when = axisTime(focus.t, span);
      detail = (hover === null ? 'Latest, ' : 'At ') + when + ' · solar ' + fmtPower(solarW) + ' · house ' + fmtPower(houseW);
      if (focus.soc !== null && focus.soc !== undefined) detail += ' · battery ' + Math.round(focus.soc) + '%';
      if (parts.length) detail += ' · ' + parts.join(', ');
    }

    var yTicks = [0, maxY / 2, maxY / 1.08];
    var xTicks = [];
    for (var xt = 0; xt <= 4; xt++) xTicks.push(t0 + span * xt / 4);
    var lines = storyLines(totals);
    var legend = [];
    for (var li = 0; li < STORY_BANDS.length; li++) {
      var band = STORY_BANDS[li];
      var bandKwh = totals.band[band.key] || 0;
      if (bandKwh < 0.005) continue;
      legend.push(e('span', { key: band.key, style: { display: 'flex', gap: '6px', alignItems: 'center' } },
        e('span', { className: 'sw', style: { background: band.color } }),
        e('span', null, band.name + ' ' + fmtKwh(bandKwh))
      ));
    }
    if (socPath) {
      legend.push(e('span', { key: 'soc', style: { display: 'flex', gap: '6px', alignItems: 'center' } },
        e('span', { style: { width: '18px', borderTop: '2px dashed #f8f9fa', display: 'inline-block' } }),
        e('span', null, 'Battery level')
      ));
    }
    var svgKids = [];
    for (var yi = 0; yi < yTicks.length; yi++) {
      var yy = yOf(yTicks[yi]);
      svgKids.push(e('line', { key: 'g' + yi, x1: PL, x2: VW - PR, y1: yy, y2: yy, stroke: 'rgba(230,237,243,0.12)' }));
      svgKids.push(e('text', { key: 'yl' + yi, x: PL - 8, y: yy + 4, textAnchor: 'end', fill: 'rgba(230,237,243,0.65)', fontSize: '11' }, fmtAxisW(yTicks[yi])));
    }
    for (var pi = 0; pi < paths.length; pi++) {
      if (!paths[pi]) continue;
      svgKids.push(e('path', { key: 'b' + pi, d: paths[pi], fill: STORY_BANDS[pi].color, fillOpacity: 0.95, stroke: 'rgba(11,15,20,0.65)', strokeWidth: 0.8 }));
    }
    if (socPath) {
      svgKids.push(e('path', { key: 'soc-halo', d: socPath, fill: 'none', stroke: '#0b0f14', strokeWidth: 3.4, strokeDasharray: '7 5', strokeLinejoin: 'round', strokeLinecap: 'round' }));
      svgKids.push(e('path', { key: 'soc', d: socPath, fill: 'none', stroke: '#f8f9fa', strokeWidth: 1.6, strokeDasharray: '7 5', strokeLinejoin: 'round', strokeLinecap: 'round' }));
      var socMarks = [0, 50, 100];
      for (var si = 0; si < socMarks.length; si++) {
        svgKids.push(e('text', {
          key: 'sr' + si,
          x: VW - 4,
          y: yPct(socMarks[si]) + 4,
          textAnchor: 'end',
          fill: 'rgba(248,249,250,0.8)',
          fontSize: '11'
        }, String(socMarks[si]) + '%'));
      }
    }
    if (focus) {
      var hx = xOf(focus.t);
      svgKids.push(e('line', { key: 'hov', x1: hx, x2: hx, y1: PT, y2: PT + plotH, stroke: 'rgba(230,237,243,0.55)', strokeWidth: 1 }));
    }
    for (var xi = 0; xi < xTicks.length; xi++) {
      svgKids.push(e('text', {
        key: 'xl' + xi,
        x: xOf(xTicks[xi]),
        y: VH - 8,
        textAnchor: xi === 0 ? 'start' : (xi === xTicks.length - 1 ? 'end' : 'middle'),
        fill: 'rgba(230,237,243,0.65)',
        fontSize: '11'
      }, axisTime(xTicks[xi], span)));
    }

    return e('div', { className: 'card' },
      e('h2', null, 'Where the power went'),
      e('div', { className: 'muted', style: { fontSize: '12px', marginBottom: '6px' } }, 'The lower shape is the solar. Colour shows whether it ran the house, filled the battery, or was sold. Orange and red on top are the house running from the battery or the grid. The dashed line is how full the battery is.'),
      e('div', { style: { fontSize: '13px', display: 'grid', gap: '4px', marginBottom: '8px' } },
        lines.map(function(line, idx) { return e('div', { key: idx }, line); })
      ),
      e('svg', {
        viewBox: '0 0 ' + VW + ' ' + VH,
        className: 'svgBox',
        style: { height: 'auto' },
        onMouseMove: function(ev) { pickIndex(ev.clientX, ev.currentTarget); },
        onMouseLeave: function() { setHover(null); },
        onTouchStart: function(ev) { if (ev.touches && ev.touches[0]) pickIndex(ev.touches[0].clientX, ev.currentTarget); },
        onTouchMove: function(ev) { if (ev.touches && ev.touches[0]) pickIndex(ev.touches[0].clientX, ev.currentTarget); }
      }, svgKids),
      e('div', { className: 'muted', style: { fontSize: '12px', marginTop: '8px' } }, detail),
      e('div', { className: 'legend', style: { marginTop: '8px' } }, legend)
    );
  }

  function Dashboard() {
    var _a = useState([]), events = _a[0], setEvents = _a[1];
    var _b = useState(null), latest = _b[0], setLatest = _b[1];
    var _c = useState('booting…'), status = _c[0], setStatus = _c[1];
    var _d = useState(null), err = _d[0], setErr = _d[1];
    var _e = useState([]), ticker = _e[0], setTicker = _e[1];
    var _f = useState('day'), range = _f[0], setRange = _f[1];
    var _off = useState(0), dayOffset = _off[0], setDayOffset = _off[1];
    var _now = useState(Date.now()), nowMs = _now[0], setNowMs = _now[1];
    var _g = useState(false), showDebug = _g[0], setShowDebug = _g[1];

    var esRef = useRef(null);
    var lastIdRef = useRef(0);
    var lastKeyRef = useRef('');
    var idSetRef = useRef({});
    var loadedSinceRef = useRef(null);
    var loadingHistoryRef = useRef(false);
    var earliestIdRef = useRef(0);
    var cancelledRef = useRef(false);

    useEffect(function() {
      var t = setInterval(function() { setNowMs(Date.now()); }, 1000);
      return function() { try { clearInterval(t); } catch (_) {} };
    }, []);

    function setHeaderStatus(text) {
      setStatus(text);
      var st = document.getElementById('status');
      if (st) st.textContent = text;
    }

    function pushTicker(msg) {
      var line = tsLabel(Date.now()) + '  ' + msg;
      setTicker(function(prev) { return uniqPush(prev, line, 80); });
    }

    function evTsMs(ev) {
      if (!ev) return null;
      var ts = get(ev, ['ts_epoch_ms'], null);
      if (!ts) ts = get(get(ev, ['data'], {}), ['ts_epoch_ms'], null);
      return ts ? Number(ts) : null;
    }

    function rebuildIdSet(list) {
      var seen = {};
      for (var i = 0; i < list.length; i++) {
        var id = list[i] && list[i].id ? Number(list[i].id) : 0;
        if (id) seen[id] = true;
      }
      idSetRef.current = seen;
      if (list.length) {
        var eid = list[0] && list[0].id ? Number(list[0].id) : 0;
        if (eid) earliestIdRef.current = eid;
      }
    }

    function trimToCap(list, cap) {
      if (!list || list.length <= cap) return list;
      var out = list.slice(list.length - cap);
      rebuildIdSet(out);
      return out;
    }

    function mergePrependBatch(batch) {
      if (!batch || !batch.length) return;
      var seen = idSetRef.current || {};
      var fresh = [];
      for (var i = 0; i < batch.length; i++) {
        var ev = batch[i];
        var id = ev && ev.id ? Number(ev.id) : 0;
        if (!id) continue;
        if (seen[id]) continue;
        seen[id] = true;
        fresh.push(ev);
      }
      if (!fresh.length) return;
      setEvents(function(prev) {
        var next = fresh.concat(prev);
        return trimToCap(next, 30000);
      });
      // keep cursor updated
      var e0 = fresh[0] && fresh[0].id ? Number(fresh[0].id) : 0;
      if (e0) earliestIdRef.current = e0;
    }

    function mergeAppendEvent(ev) {
      var id = ev && ev.id ? Number(ev.id) : 0;
      if (id) {
        var seen = idSetRef.current || {};
        if (seen[id]) return;
        seen[id] = true;
      }
      setEvents(function(prev) {
        var next = prev.concat([ev]);
        return trimToCap(next, 30000);
      });
    }

    function loadHistoryWindow(sinceMs, replaceAll) {
      if (!sinceMs || !isFinite(Number(sinceMs))) return Promise.resolve();
      if (cancelledRef.current) return Promise.resolve();
      if (loadingHistoryRef.current) return Promise.resolve();

      // If we've already loaded at least this far back, nothing to do.
      if (!replaceAll && loadedSinceRef.current !== null) {
        if (Number(loadedSinceRef.current) <= Number(sinceMs) + 1000) return Promise.resolve();
      }

      loadingHistoryRef.current = true;

      var batchN = 2000;
      var newestEv = null;
      var total = 0;

      if (replaceAll) {
        idSetRef.current = {};
        loadedSinceRef.current = null;
        earliestIdRef.current = 0;
        setEvents([]);
      }

      var beforeId = 0;
      if (!replaceAll && earliestIdRef.current) beforeId = Number(earliestIdRef.current) || 0;
      if (!beforeId) beforeId = (Number(lastIdRef.current) || 0) + 1;

      function step() {
        if (cancelledRef.current) return Promise.resolve(false);
        var url = '/api/events?before_id=' + String(beforeId) + '&limit=' + String(batchN) + '&since_epoch_ms=' + String(Math.floor(Number(sinceMs)));
        return fetchJSON(url).then(function(res) {
          if (cancelledRef.current) return false;
          var page = (res && res.events) ? res.events : [];
          if (!page.length) return false;

          if (!newestEv) newestEv = page[page.length - 1];

          var newBefore = page[0] && page[0].id ? Number(page[0].id) : 0;
          if (!newBefore || newBefore >= beforeId) return false;

          if (replaceAll && total === 0) {
            // First batch becomes our base list.
            var seen0 = idSetRef.current || {};
            var fresh0 = [];
            for (var i0 = 0; i0 < page.length; i0++) {
              var ev0 = page[i0];
              var id0 = ev0 && ev0.id ? Number(ev0.id) : 0;
              if (!id0) continue;
              if (seen0[id0]) continue;
              seen0[id0] = true;
              fresh0.push(ev0);
            }
            total += fresh0.length;
            setEvents(function(_) {
              var next0 = trimToCap(fresh0, 30000);
              return next0;
            });
            if (fresh0.length) {
              var e00 = fresh0[0] && fresh0[0].id ? Number(fresh0[0].id) : 0;
              if (e00) earliestIdRef.current = e00;
            }
          } else {
            mergePrependBatch(page);
            total += page.length;
          }

          beforeId = newBefore;
          setHeaderStatus('loading history… (' + String(total) + ' rows)');

          if (page.length < batchN) return false;
          return step();
        });
      }

      return step().then(function() {
        if (newestEv) {
          try { lastKeyRef.current = importantKey(newestEv); } catch (_) {}
        }
        loadedSinceRef.current = Number(sinceMs);
      }).catch(function(e2) {
        setErr(String(e2));
      }).then(function() {
        loadingHistoryRef.current = false;
      });
    }

    function importantKey(ev) {
      var d = ev.data || {};
      var dec = get(d, ['decision'], {}) || {};
      var act = get(d, ['actuation'], {}) || {};
      var gw = get(d, ['sources','goodwe'], {}) || {};
      var alpha = get(d, ['sources','alpha'], {}) || {};
      var amber = get(d, ['sources','amber'], {}) || {};
      return [
        String(!!dec.export_costs),
        String(dec.want_pct),
        String(dec.want_enabled),
        String(dec.reason || ''),
        String(!!act.write_attempted),
        String(!!act.write_ok),
        String(act.write_error || ''),
        String(gw.meter_ok),
        String(gw.wifi_pct),
        String(alpha.ok),
        String(alpha.soc_pct),
        String(amber.state),
      ].join('|');
    }

    function maybeTicker(prevEv, ev) {
      if (!prevEv) return;
      var pd = prevEv.data || {};
      var d = ev.data || {};
      var pdec = get(pd, ['decision'], {}) || {};
      var dec = get(d, ['decision'], {}) || {};
      var pact = get(pd, ['actuation'], {}) || {};
      var act = get(d, ['actuation'], {}) || {};
      var psrc = get(pd, ['sources'], {}) || {};
      var src = get(d, ['sources'], {}) || {};
      var pgw = get(psrc, ['goodwe'], {}) || {};
      var gw = get(src, ['goodwe'], {}) || {};
      var palpha = get(psrc, ['alpha'], {}) || {};
      var alpha = get(src, ['alpha'], {}) || {};
      var pamber = get(psrc, ['amber'], {}) || {};
      var amber = get(src, ['amber'], {}) || {};

      function changed(a,b) { return String(a) !== String(b); }

      if (changed(pdec.export_costs, dec.export_costs)) pushTicker(dec.export_costs ? 'Started holding export' : 'Export allowed again');
      if (changed(pdec.want_pct, dec.want_pct)) pushTicker('Inverter limit → ' + fmt(dec.want_pct, '%'));
      if (act.write_attempted && !pact.write_attempted) {
        pushTicker('write attempt (want ' + fmt(dec.want_pct, '%') + ')');
      }
      if (changed(pact.write_ok, act.write_ok) && act.write_attempted) {
        if (act.write_ok) pushTicker('write OK');
        else pushTicker('write FAILED: ' + String(act.write_error || ''));
      }
      if (changed(pgw.meter_ok, gw.meter_ok)) pushTicker('GoodWe meterOK → ' + String(gw.meter_ok));
      if (changed(pgw.wifi_pct, gw.wifi_pct)) pushTicker('GoodWe wifi → ' + fmt(gw.wifi_pct, '%'));
      if (changed(palpha.ok, alpha.ok)) pushTicker('Alpha ok → ' + String(alpha.ok));
      if (changed(pamber.state, amber.state)) pushTicker('Amber state → ' + String(amber.state));
    }

    function connectSSE() {
      if (esRef.current) {
        try { esRef.current.close(); } catch (_) {}
        esRef.current = null;
      }

      var lastId = lastIdRef.current || 0;
      var url = '/api/sse/events?after_id=' + String(lastId);
      setHeaderStatus('connecting SSE (after_id=' + String(lastId) + ')');

      var es;
      try { es = new EventSource(url); }
      catch (e2) { setErr(String(e2)); setHeaderStatus('EventSource failed'); return; }

      esRef.current = es;

      es.addEventListener('event', function(msg) {
        try {
          var ev = JSON.parse(msg.data);
          if (ev && ev.id) lastIdRef.current = Math.max(lastIdRef.current, ev.id);
          setLatest(ev);
          mergeAppendEvent(ev);
          setHeaderStatus('connected (last id: ' + String(lastIdRef.current) + ')');
        } catch (e3) {
          setErr('SSE parse error: ' + e3);
        }
      });

      es.onerror = function() {
        setHeaderStatus('SSE disconnected - retrying…');
        try { es.close(); } catch (_) {}
        esRef.current = null;
        setTimeout(function() { connectSSE(); }, 2000);
      };
    }
    useEffect(function() {
      cancelledRef.current = false;

      function boot() {
        setErr(null);
        setHeaderStatus('loading latest…');
        fetchJSON('/api/events/latest').then(function(lat) {
          if (cancelledRef.current) return;
          setLatest(lat);
          lastIdRef.current = lat.id || 0;

          var lt = evTsMs(lat) || Date.now();
          var sinceMs = rangeSinceMs(range, lt, dayOffset);

          setHeaderStatus('loading history (' + String(range) + ')…');
          return loadHistoryWindow(sinceMs, true);
        }).then(function() {
          if (cancelledRef.current) return;
          setHeaderStatus('api ok (latest id: ' + String(lastIdRef.current) + ') - connecting SSE…');
          connectSSE();
        }).catch(function(e2) {
          if (cancelledRef.current) return;
          setErr(String(e2));
          setHeaderStatus('api failed');
        });
      }

      boot();

      return function() {
        cancelledRef.current = true;
        if (esRef.current) { try { esRef.current.close(); } catch (_) {} esRef.current = null; }
      };
    }, []);

    // Track earliest id for backward paging.
    useEffect(function() {
      if (events && events.length) {
        var eid = events[0] && events[0].id ? Number(events[0].id) : 0;
        if (eid) earliestIdRef.current = eid;
      }
    }, [events]);

    // If the user switches to a wider range (e.g. 24h), backfill older rows in batches.
    useEffect(function() {
      if (!latest) return;
      if (cancelledRef.current) return;

      var lt = evTsMs(latest);
      if (!lt) return;
      var sinceMs = rangeSinceMs(range, lt, dayOffset);

      if (loadedSinceRef.current !== null) {
        if (Number(loadedSinceRef.current) <= Number(sinceMs) + 1000) return;
      }

      // Don't interrupt initial boot load.
      if (loadingHistoryRef.current) return;
      if (!earliestIdRef.current) return;

      setHeaderStatus('loading history…');
      loadHistoryWindow(sinceMs, false).then(function() {
        if (cancelledRef.current) return;
        // Leave the header in a sensible state; SSE will update it on next event.
        setHeaderStatus('connected (last id: ' + String(lastIdRef.current) + ')');
      });
    }, [range, latest, dayOffset]);

    // update ticker on latest change
    useEffect(function() {
      if (!latest) return;
      setEvents(function(prev) {
        if (!prev.length) return prev;
        var prevEv = prev[prev.length - 1];
        if (prevEv && prevEv.id === latest.id) return prev;
        // ticker based on previous event
        try { maybeTicker(prevEv, latest); } catch (_) {}
        return prev;
      });
    }, [latest]);

    var viewEvents = useMemo(function() {
      if (!events.length) return events;
      var lastTs = get(events[events.length - 1], ['ts_epoch_ms'], null) || get(get(events[events.length - 1], ['data'], {}), ['ts_epoch_ms'], null);
      if (!lastTs) return events;

      var minTs = rangeSinceMs(range, lastTs, dayOffset);
      var maxTs = null;
      if (range === 'day') maxTs = dayWindow(lastTs, dayOffset).end;
      var out = [];
      for (var i = 0; i < events.length; i++) {
        var ev = events[i];
        var ts = get(ev, ['ts_epoch_ms'], null);
        if (!ts) ts = get(get(ev, ['data'], {}), ['ts_epoch_ms'], null);
        if (ts && ts >= minTs && (maxTs === null || ts < maxTs)) out.push(ev);
      }
      return out;
    }, [events, range, dayOffset]);

    // push ticker for new events list changes (by comparing keys)
    useEffect(function() {
      if (!events.length) return;
      var last = events[events.length - 1];
      var k = importantKey(last);
      if (k !== lastKeyRef.current) {
        // don't spam on boot, only once we have a previous key
        if (lastKeyRef.current) {
          try { maybeTicker(events.length > 1 ? events[events.length - 2] : null, last); } catch (_) {}
        }
        lastKeyRef.current = k;
      }
    }, [events]);

    var cards = useMemo(function() {
      var ev = latest || (events.length ? events[events.length - 1] : null);
      if (!ev) return null;
      var d = ev.data || {};
      var src = get(d, ['sources'], {}) || {};
      var amber = get(src, ['amber'], {}) || {};
      var alpha = get(src, ['alpha'], {}) || {};
      var gw = get(src, ['goodwe'], {}) || {};
      var dec = get(d, ['decision'], {}) || {};
      var act = get(d, ['actuation'], {}) || {};

      var writeText = 'not attempted';
      if (act.write_attempted) writeText = act.write_ok ? 'ok' : ('failed: ' + String(act.write_error || ''));
      var wantLimit = fmt(dec.want_pct, '%');
      if (dec.target_w) wantLimit = fmt(dec.want_pct, '%') + ' (~' + fmt(dec.target_w, 'W') + ')';

      var eventTsMs = get(d, ['ts_epoch_ms'], null);

      function adjAge(age, ts) {
        var a = Number(age);
        var t = Number(ts);
        if (!isFinite(a) || !isFinite(t)) return age;
        var v = a + (nowMs - t) / 1000.0;
        if (!isFinite(v)) return age;
        if (v < 0) v = 0;
        return Math.floor(v);
      }

      var amberAge = adjAge(amber.age_s, eventTsMs);
      var alphaAge = adjAge(alpha.age_s, eventTsMs);
      var amberPill = (amber.state === 'ok') ? 'ok' : (amber.state ? 'warn' : 'warn');
      var alphaPill = (alpha.ok) ? 'ok' : 'warn';

      return e('div', { className: 'grid' },
        e('div', { className: 'card' },
          e('h2', null, 'Decision'),
          e('div', { className: 'kv' },
            e('div', null, 'Export'), e('div', { className: 'muted' }, dec.export_costs ? 'holding near zero' : 'allowed'),
            e('div', null, 'Inverter limit'), e('div', { className: 'muted' }, wantLimit),
            e('div', null, 'Inverter'), e('div', { className: 'muted' }, dec.want_enabled ? 'on' : 'off'),
            e('div', null, 'Last write'), e('div', { className: 'muted' }, writeText)
          )
        ),
        e('div', { className: 'card' },
          e('h2', null, 'Prices'),
          e('div', { className: 'row' },
            buildPill(amberPill, amber.state === 'ok' ? 'live' : 'stale'),
            e('span', { className: 'muted', style: { fontSize: '12px' } }, 'age ' + fmt(amberAge, 's'))
          ),
          e('div', { className: 'kv' },
            e('div', null, 'Cost of power'), e('div', { className: 'muted' }, fmt(amber.import_c, ' c')),
            e('div', null, 'Paid for export'), e('div', { className: 'muted' }, fmt(amber.feedin_c, ' c'))
          )
        ),
        e('div', { className: 'card' },
          e('h2', null, 'House'),
          e('div', { className: 'row' },
            buildPill(alphaPill, alpha.ok ? 'live' : 'stale'),
            e('span', { className: 'muted', style: { fontSize: '12px' } }, 'age ' + fmt(alphaAge, 's'))
          ),
          e('div', { className: 'kv' },
            e('div', null, 'Battery level'), e('div', { className: 'muted' }, fmt(alpha.soc_pct, '%')),
            e('div', null, 'House load'), e('div', { className: 'muted' }, fmt(alpha.pload_w, ' W')),
            e('div', null, 'Battery'), e('div', { className: 'muted' }, (function() {
              var w = Number(alpha.pbat_w);
              if (!isFinite(w)) return '—';
              if (Math.abs(w) < 40) return 'idle';
              return (w > 0 ? 'charging ' : 'discharging ') + Math.abs(Math.round(w)) + ' W';
            })()),
            e('div', null, 'Grid'), e('div', { className: 'muted' }, (function() {
              var w = Number(alpha.pgrid_w);
              if (!isFinite(w)) return '—';
              if (Math.abs(w) < 40) return 'idle';
              return (w > 0 ? 'importing ' : 'exporting ') + Math.abs(Math.round(w)) + ' W';
            })())
          )
        ),
        e('div', { className: 'card' },
          e('h2', null, 'Solar inverter'),
          e('div', { className: 'kv' },
            e('div', null, 'Producing'), e('div', { className: 'muted' }, fmt(gw.gen_w, ' W')),
            e('div', null, 'Available'), e('div', { className: 'muted' }, fmt(gw.pv_est_w, ' W')),
            e('div', null, 'Temperature'), e('div', { className: 'muted' }, fmt(gw.temp_c, ' C'))
          )
        )
      );
    }, [latest, events, nowMs]);

    var anchorTs = nowMs;
    if (events.length) {
      var anchorEvTs = get(events[events.length - 1], ['ts_epoch_ms'], null);
      if (!anchorEvTs) anchorEvTs = get(get(events[events.length - 1], ['data'], {}), ['ts_epoch_ms'], null);
      if (anchorEvTs) anchorTs = Number(anchorEvTs);
    }

    var story = useMemo(function() {
      var built = buildPowerStory(viewEvents);
      if (range === 'day' && built.totals) {
        var w = dayWindow(anchorTs, dayOffset);
        built.totals.t0 = w.start;
        built.totals.t1 = dayOffset ? (w.start + 24 * 3600 * 1000) : anchorTs;
        if (!(built.totals.t1 > built.totals.t0)) built.totals.t1 = built.totals.t0 + 60 * 1000;
      }
      return built;
    }, [viewEvents, range, dayOffset, anchorTs]);

    return e('div', null,
      err ? e('div', { className: 'err' }, e('pre', null, String(err))) : null,
      e('div', { className: 'card' },
        e('div', { className: 'row' },
          e('span', { className: 'muted', style: { fontSize: '12px' } }, 'View range:'),
          e('select', {
            className: 'sel',
            value: range,
            onChange: function(ev) { setRange(ev.target.value); }
          },
            e('option', { value: 'day' }, 'Day'),
            e('option', { value: '15m' }, '15m'),
            e('option', { value: '1h' }, '1h'),
            e('option', { value: '6h' }, '6h'),
            e('option', { value: '24h' }, '24h')
          ),
          range === 'day' ? e('button', { className: 'btn', onClick: function() { setDayOffset(dayOffset + 1); } }, 'Earlier') : null,
          range === 'day' ? e('button', {
            className: 'btn',
            disabled: dayOffset === 0,
            onClick: function() { if (dayOffset > 0) setDayOffset(dayOffset - 1); }
          }, 'Later') : null,
          range === 'day' ? e('span', { className: 'muted', style: { fontSize: '12px' } }, dayWindowLabel(anchorTs, dayOffset)) : null,
          e('button', { className: 'btn', onClick: function() { setShowDebug(!showDebug); } }, showDebug ? 'Hide debug' : 'Show debug'),
          e('span', { className: 'muted', style: { fontSize: '12px' } }, 'events in view: ' + String(viewEvents.length))
        )
      ),
      cards,
      e(PowerStory, { story: story }),
      e('div', { className: 'grid' },
        e('div', { className: 'card' },
          e('h2', null, 'What changed'),
          e('div', { className: 'muted', style: { fontSize: '12px', marginBottom: '8px' } }, 'Export turning on or off, and changes to the inverter limit.'),
          e('div', { className: 'ticker' }, (ticker.length ? ticker.join('\\n') : '—'))
        ),
        showDebug ? e('div', { className: 'card' },
          e('h2', null, 'Latest raw reading'),
          e('div', { className: 'tooltip muted' }, latest ? JSON.stringify({
            id: latest.id,
            ts_local: latest.ts_local,
            export_costs: get(get(latest, ['data'], {}), ['decision','export_costs'], null),
            want_pct: get(get(latest, ['data'], {}), ['decision','want_pct'], null),
            reason: get(get(latest, ['data'], {}), ['decision','reason'], null),
            gw_gen: get(get(latest, ['data'], {}), ['sources','goodwe','gen_w'], null),
            alpha_pgrid: get(get(latest, ['data'], {}), ['sources','alpha','pgrid_w'], null),
            amber_feedin: get(get(latest, ['data'], {}), ['sources','amber','feedin_c'], null),
          }, null, 2) : '—')
        ) : null
      ),
      showDebug ? e(EventTable, { events: events }) : null
    );
  }

  function pageName() {
    var h = (window.location.hash || '').toLowerCase();
    if (h.indexOf('history') >= 0) return 'history';
    return 'now';
  }

  function App() {
    var _p = useState(pageName()), page = _p[0], setPage = _p[1];
    useEffect(function() {
      function onHash() { setPage(pageName()); }
      window.addEventListener('hashchange', onHash);
      return function() { window.removeEventListener('hashchange', onHash); };
    }, []);
    return page === 'history' ? e(Dashboard) : e(LiveNow);
  }

  try {
    var rootEl = document.getElementById('root');
    if (!rootEl) return;
    if (ReactDOM.createRoot) {
      ReactDOM.createRoot(rootEl).render(e(App));
    } else {
      ReactDOM.render(e(App), rootEl);
    }
  } catch (e2) {
    var st = document.getElementById('status');
    if (st) st.textContent = 'render failed';
    var box = document.getElementById('bootError');
    var pre = document.getElementById('bootErrorText');
    if (box && pre) { box.style.display = 'block'; pre.textContent = String(e2); }
  }
})();"""

@app.get("/js_ping")
def js_ping() -> Response:
    # Used by the browser to confirm JS executed.
    logger.debug("js_ping")
    return Response(content=b"ok", media_type="text/plain", headers={"cache-control": "no-store"})



def _serve_static_file(abs_path: str, media_type: str) -> Response:
    """Serve a local file under ui_static/.

    We keep this very small/specific (rather than a generic directory listing) to avoid
    accidentally exposing files. Missing files return 404 so the UI can fall back to CDN.
    """
    if not os.path.isfile(abs_path):
        return Response(content=b"not found", media_type="text/plain", status_code=404, headers={"cache-control": "no-store"})
    try:
        with open(abs_path, "rb") as f:
            data = f.read()
    except Exception:
        logger.exception("static read failed path=%s", abs_path)
        return Response(content=b"error", media_type="text/plain", status_code=500, headers={"cache-control": "no-store"})

    if media_type.startswith("application/javascript"):
        sample = data[:256].lstrip()
        if sample.startswith(b"<!doctype") or sample.startswith(b"<html") or sample.startswith(b"<?xml"):
            logger.warning("static vendor file looks like HTML, refusing path=%s", abs_path)
            return Response(content=b"not found", media_type="text/plain", status_code=404, headers={"cache-control": "no-store"})

    return Response(
        content=data,
        media_type=media_type,
        headers={"cache-control": "public, max-age=31536000, immutable"},
    )


@app.get("/vendor/react.production.min.js")
def vendor_react_prod() -> Response:
    return _serve_static_file(os.path.join(VENDOR_DIR, "react.production.min.js"), "application/javascript; charset=utf-8")


@app.get("/vendor/react-dom.production.min.js")
def vendor_react_dom_prod() -> Response:
    return _serve_static_file(os.path.join(VENDOR_DIR, "react-dom.production.min.js"), "application/javascript; charset=utf-8")


@app.get("/classic", response_class=HTMLResponse)
def classic_index(request: Request) -> HTMLResponse:
    refresh_sec = _q_int(request, "refresh", "UI_REFRESH_SEC", "ui_refresh_sec", default=UI_REFRESH_SEC_DEFAULT)
    if refresh_sec is None:
        refresh_sec = UI_REFRESH_SEC_DEFAULT
    if refresh_sec < 0:
        refresh_sec = 0
    if refresh_sec > 3600:
        refresh_sec = 3600

    nojs = _q_bool(request, "nojs", "no_js", default=False)

    latest, recent, db_error = _load_latest_and_recent(limit=50)
    display = _extract_display(latest)

    rows_html: List[str] = []
    for e in recent:
        data = normalize_event_payload(e.get("data") or {})
        sources = (data.get("sources") or {}) if isinstance(data, dict) else {}
        amber = sources.get("amber") or {}
        feedin = amber.get("feedin_c")
        decision = (data.get("decision") or {}) if isinstance(data, dict) else {}
        export_costs = decision.get("export_costs")
        want_pct = decision.get("want_pct", e.get("want_pct"))
        reason = decision.get("reason", e.get("reason"))

        rows_html.append(
            "<tr>"
            f"<td>{_html_escape(e.get('id'))}</td>"
            f"<td>{_html_escape(e.get('ts_local'))}</td>"
            f"<td>{_html_escape(feedin)}c</td>"
            f"<td>{_html_escape(export_costs)}</td>"
            f"<td>{_html_escape(want_pct)}%</td>"
            f"<td>{_html_escape(str(reason)[:120] if reason is not None else '-')}</td>"
            "</tr>"
        )

    meta_refresh = ""
    if refresh_sec and refresh_sec > 0:
        meta_refresh = f'<meta http-equiv="refresh" content="{refresh_sec}" />'

    db_err_block = ""
    if db_error:
        db_err_block = (
            '<div class="err"><h2>DB error</h2>'
            f'<pre>{_html_escape(db_error)}</pre></div>'
        )

    mode = "proxied" if UI_PROXY_API else "direct"
    status = f"server render ok (latest id {latest.get('id') if latest else 0})"
    if refresh_sec and refresh_sec > 0:
        status += f" - refresh {refresh_sec}s"
    else:
        status += " - SSE mode"

    refresh_label = "off (SSE live)" if refresh_sec == 0 else f"{refresh_sec}s (server refresh)"
    script_tag = "" if nojs else f'<script src="/app.js?v={BUILD_ID}"></script>'

    html_doc = _HTML_TEMPLATE
    html_doc = html_doc.replace("__META_REFRESH__", meta_refresh)
    html_doc = html_doc.replace("__BUILD__", BUILD_ID)
    html_doc = html_doc.replace("__MODE__", mode)
    html_doc = html_doc.replace("__STATUS__", _html_escape(status))
    html_doc = html_doc.replace("__DB_PATH__", _html_escape(DB_PATH))
    html_doc = html_doc.replace("__REFRESH_LABEL__", _html_escape(refresh_label))
    html_doc = html_doc.replace("__DB_ERROR__", db_err_block)
    html_doc = html_doc.replace("__ROWS__", "".join(rows_html) if rows_html else "")
    html_doc = html_doc.replace("__SCRIPT_TAG__", script_tag)

    for k, v in display.items():
        html_doc = html_doc.replace(f"__{k}__", _html_escape(v))

    return HTMLResponse(content=html_doc, headers={"cache-control": "no-store"})

@app.get("/", response_class=HTMLResponse)
def index(request: Request) -> HTMLResponse:
    # React-based UI (served without a build step).
    mode = "proxied" if UI_PROXY_API else "direct"
    html_doc = _REACT_HTML_TEMPLATE
    html_doc = html_doc.replace("__BUILD__", BUILD_ID)
    html_doc = html_doc.replace("__MODE__", mode)
    html_doc = html_doc.replace("__DB_PATH__", _html_escape(DB_PATH))
    html_doc = html_doc.replace("__API_UPSTREAM__", _html_escape(API_UPSTREAM))
    html_doc = html_doc.replace("__CDN_FALLBACK__", "true" if UI_REACT_CDN_FALLBACK else "false")
    return HTMLResponse(content=html_doc, headers={"cache-control": "no-store"})


@app.get("/react")
def react_redirect() -> RedirectResponse:
    return RedirectResponse(url="/", status_code=307)


@app.get("/react_app.js")
def react_app_js() -> Response:
    return Response(
        content=_REACT_APP_JS,
        media_type="application/javascript; charset=utf-8",
        headers={"cache-control": "no-store"},
    )

@app.get("/app.js")
def app_js() -> Response:
    return Response(
        content=_JS_TEMPLATE,
        media_type="application/javascript; charset=utf-8",
        headers={"cache-control": "no-store"},
    )


if __name__ == "__main__":
    import uvicorn

    # Rotating file logs (LOG_DIR/ui.log) + optional stdout
    debug_default = _env("DEBUG", "").strip().lower() in ("1", "true", "yes", "y", "on")
    setup_logging("ui", debug_default=debug_default)

    host = _env("UI_HOST", "0.0.0.0")
    port = _env_int("UI_PORT", 8000)

    logger.info("[start] ui host=%s port=%s api_upstream=%s ui_proxy_api=%s db=%s", host, port, API_UPSTREAM, UI_PROXY_API, DB_PATH)

    uvicorn.run(app, host=host, port=port, log_level="info", log_config=None)
