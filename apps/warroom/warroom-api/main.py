import csv
import hashlib
import io
import json
import os
import re
import subprocess
from datetime import datetime, timezone
from typing import Any, Dict, List, Optional

import httpx
import psycopg
from fastapi import FastAPI, File, Form, HTTPException, Query, UploadFile
from fastapi.middleware.cors import CORSMiddleware
from pydantic import BaseModel

DATABASE_URL = os.getenv(
    "DATABASE_URL",
    "postgresql://warroom:warroom_pass@warroom-pg:5432/warroom",
)
GEMINI_API_KEY = os.getenv("GEMINI_API_KEY", "").strip()
GEMINI_MODEL = os.getenv("GEMINI_MODEL", "gemini-3.5-flash-lite").strip()

COMUNAS_CABA: Dict[str, List[str]] = {
    "Comuna 1": ["Retiro", "San Nicolás", "Puerto Madero", "San Telmo", "Montserrat", "Constitución"],
    "Comuna 2": ["Recoleta"],
    "Comuna 3": ["Balvanera", "San Cristóbal"],
    "Comuna 4": ["Nueva Pompeya", "Barracas", "Parque Patricios", "La Boca"],
    "Comuna 5": ["Almagro", "Boedo"],
    "Comuna 6": ["Caballito"],
    "Comuna 7": ["Flores", "Parque Chacabuco"],
    "Comuna 8": ["Villa Soldati", "Villa Riachuelo", "Villa Lugano"],
    "Comuna 9": ["Liniers", "Mataderos", "Parque Avellaneda"],
    "Comuna 10": ["Villa Real", "Monte Castro", "Versalles", "Floresta", "Vélez Sarsfield", "Villa Luro"],
    "Comuna 11": ["Villa General Mitre", "Villa Devoto", "Villa del Parque", "Villa Santa Rita"],
    "Comuna 12": ["Coghlan", "Saavedra", "Villa Urquiza", "Villa Pueyrredón"],
    "Comuna 13": ["Núñez", "Belgrano", "Colegiales"],
    "Comuna 14": ["Palermo"],
    "Comuna 15": ["Chacarita", "Villa Crespo", "La Paternal", "Villa Ortúzar", "Agronomía", "Parque Chas"],
}

BARRIO_TO_COMUNA: Dict[str, str] = {
    barrio.lower(): comuna
    for comuna, barrios in COMUNAS_CABA.items()
    for barrio in barrios
}

app = FastAPI(title="WarRoom Analytics API", version="0.4.0")

app.add_middleware(
    CORSMiddleware,
    allow_origins=["*"],
    allow_credentials=True,
    allow_methods=["*"],
    allow_headers=["*"],
)


def get_conn():
    return psycopg.connect(DATABASE_URL, autocommit=True)


def init_db():
    with get_conn() as conn:
        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS metricas (
                id SERIAL PRIMARY KEY,
                fecha_carga TIMESTAMP NOT NULL DEFAULT NOW(),
                vocero TEXT NOT NULL,
                plataforma TEXT NOT NULL,
                tematica TEXT NOT NULL,
                formato TEXT NOT NULL,
                barrio TEXT NOT NULL,
                comuna TEXT DEFAULT 'Comuna 14',
                evento TEXT DEFAULT '',
                titulo TEXT DEFAULT '',
                vistas BIGINT DEFAULT 0,
                alcance BIGINT DEFAULT 0,
                compartidos BIGINT DEFAULT 0,
                retencion_pct DOUBLE PRECISION DEFAULT 0,
                interacciones BIGINT DEFAULT 0,
                engagement_pct DOUBLE PRECISION DEFAULT 0,
                viralidad_pct DOUBLE PRECISION DEFAULT 0,
                diagnostico_ia TEXT DEFAULT ''
            );
            """
        )
        for sql in [
            "ALTER TABLE metricas ADD COLUMN IF NOT EXISTS comuna TEXT DEFAULT 'Comuna 14';",
            "ALTER TABLE metricas ADD COLUMN IF NOT EXISTS evento TEXT DEFAULT '';",
            "ALTER TABLE metricas ADD COLUMN IF NOT EXISTS compartidos BIGINT DEFAULT 0;",
            "ALTER TABLE metricas ADD COLUMN IF NOT EXISTS engagement_pct DOUBLE PRECISION DEFAULT 0;",
            "ALTER TABLE metricas ADD COLUMN IF NOT EXISTS viralidad_pct DOUBLE PRECISION DEFAULT 0;",
            "ALTER TABLE metricas ADD COLUMN IF NOT EXISTS diagnostico_ia TEXT DEFAULT '';",
        ]:
            conn.execute(sql)
        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS metricas_snapshots (
                id SERIAL PRIMARY KEY,
                metrica_id INTEGER REFERENCES metricas(id) ON DELETE CASCADE,
                url TEXT NOT NULL,
                url_hash TEXT NOT NULL,
                captured_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
                fuente TEXT NOT NULL DEFAULT 'scraper',
                vistas BIGINT,
                me_gusta BIGINT,
                comentarios BIGINT,
                compartidos BIGINT,
                guardados BIGINT,
                alcance BIGINT,
                duracion_seg INTEGER,
                confianza TEXT NOT NULL DEFAULT 'media'
            );
            """
        )
        conn.execute(
            """
            CREATE INDEX IF NOT EXISTS idx_snapshots_url_hash_time
                ON metricas_snapshots(url_hash, captured_at DESC);
            """
        )


@app.on_event("startup")
def on_startup():
    init_db()


def _parse_int(val: Any) -> int:
    if val is None:
        return 0
    s = str(val).strip()
    if not s or s.lower() in ("n/a", "na", "-", "--", "none", "null"):
        return 0
    cleaned = re.sub(r"[^\d.-]", "", s.replace(".", "").replace(",", ""))
    try:
        return int(float(cleaned))
    except ValueError:
        return 0


def _parse_float(val: Any) -> float:
    if val is None:
        return 0.0
    s = str(val).strip()
    if not s or s.lower() in ("n/a", "na", "-", "--", "none", "null"):
        return 0.0
    cleaned = s.replace("%", "").replace(",", ".").strip()
    try:
        return float(cleaned)
    except ValueError:
        return 0.0


def _pick_col(row: Dict[str, Any], candidates: List[str], default: Any = "") -> Any:
    lower_map = {k.strip().lower(): v for k, v in row.items() if k is not None}
    for c in candidates:
        key = c.lower()
        if key in lower_map and lower_map[key] not in (None, ""):
            return lower_map[key]
    return default


def _infer_comuna(barrio: str, explicit_comuna: str = "") -> str:
    if explicit_comuna and explicit_comuna.strip():
        return explicit_comuna.strip()
    return BARRIO_TO_COMUNA.get(barrio.strip().lower(), "CABA")


def _compute_rates(
    vistas: int,
    alcance: int,
    compartidos: int,
    interacciones: int,
    eng_explicit: float = 0.0,
    vir_explicit: float = 0.0,
) -> tuple[float, float]:
    base = alcance if alcance > 0 else vistas
    eng = round(eng_explicit, 2) if eng_explicit > 0 else (
        round((interacciones / base) * 100, 2) if base > 0 and interacciones > 0 else 0.0
    )
    vir = round(vir_explicit, 2) if vir_explicit > 0 else (
        round((compartidos / base) * 100, 2) if base > 0 and compartidos > 0 else 0.0
    )
    return eng, vir


def _sanitize_error(exc: Exception) -> str:
    msg = str(exc)
    msg = re.sub(r"key=[A-Za-z0-9._-]+", "key=***", msg)
    msg = re.sub(r"AQ\.[A-Za-z0-9._-]+", "AQ.***", msg)
    return msg[:300]


async def _call_gemini(prompt: str) -> tuple[Optional[str], Optional[str]]:
    import asyncio
    if not GEMINI_API_KEY:
        return None, "GEMINI_API_KEY no configurada"
    headers = {"Content-Type": "application/json", "x-goog-api-key": GEMINI_API_KEY}
    fallback_model = os.getenv("GEMINI_FALLBACK_MODEL", "gemini-2.5-flash").strip()
    models = [GEMINI_MODEL] + ([fallback_model] if fallback_model and fallback_model != GEMINI_MODEL else [])

    def _extract_text(data: dict) -> tuple[str, str]:
        cands = data.get("candidates") or []
        if not cands:
            return "", "sin-candidates"
        cand = cands[0] or {}
        finish = str(cand.get("finishReason") or "")
        parts = (cand.get("content") or {}).get("parts") or []
        chunks = [
            str(pt.get("text") or "")
            for pt in parts
            if isinstance(pt, dict) and not pt.get("thought") and pt.get("text")
        ]
        if not chunks:
            chunks = [str(pt.get("text") or "") for pt in parts if isinstance(pt, dict) and pt.get("text")]
        return "".join(chunks).strip(), finish

    last_err: Optional[str] = None
    try:
        async with httpx.AsyncClient(timeout=60.0) as client:
            for model_name in models:
                url = f"https://generativelanguage.googleapis.com/v1beta/models/{model_name}:generateContent"
                for max_tokens in (2048, 4096):
                    payload = {
                        "contents": [{"parts": [{"text": prompt}]}],
                        "generationConfig": {"maxOutputTokens": max_tokens},
                    }
                    for attempt in range(3):
                        try:
                            r = await client.post(url, json=payload, headers=headers)
                            if r.status_code in (429, 500, 502, 503, 504):
                                last_err = f"{model_name} HTTP {r.status_code}"
                                if attempt < 2:
                                    await asyncio.sleep(1.5 * (2 ** attempt))
                                    continue
                                break
                            r.raise_for_status()
                            texto, finish = _extract_text(r.json())
                            if texto and (finish != "MAX_TOKENS" or len(texto) > 120 or max_tokens == 4096):
                                return texto, None
                            last_err = "Respuesta vacía o truncada de Gemini"
                            break
                        except httpx.HTTPStatusError as exc:
                            last_err = _sanitize_error(exc)
                            break
                        except Exception as exc:
                            last_err = _sanitize_error(exc)
                            if attempt < 2:
                                await asyncio.sleep(1.5 * (2 ** attempt))
                                continue
                            break
                    else:
                        continue
                    if last_err and "HTTP 503" in last_err:
                        break
            return None, last_err or "No se pudo obtener respuesta de Gemini"
    except Exception as exc:
        return None, _sanitize_error(exc)

@app.get("/api/health")
def health():
    try:
        with get_conn() as conn:
            conn.execute("SELECT 1")
        return {"status": "ok", "db": "connected", "model": GEMINI_MODEL}
    except Exception as exc:
        raise HTTPException(status_code=500, detail=_sanitize_error(exc))


@app.get("/api/dashboard")
def get_dashboard():
    init_db()
    with get_conn() as conn:
        rows = conn.execute(
            """
            SELECT
                tematica,
                formato,
                COUNT(*) AS piezas,
                COALESCE(SUM(vistas), 0) AS vistas_totales,
                COALESCE(SUM(alcance), 0) AS alcance_totales,
                COALESCE(ROUND(AVG(retencion_pct)::numeric, 1), 0) AS retencion_promedio,
                COALESCE(SUM(interacciones), 0) AS interacciones_totales,
                COALESCE(ROUND(AVG(engagement_pct)::numeric, 2), 0) AS engagement_promedio,
                COALESCE(ROUND(AVG(viralidad_pct)::numeric, 2), 0) AS viralidad_promedio
            FROM metricas
            GROUP BY tematica, formato
            ORDER BY vistas_totales DESC;
            """
        ).fetchall()

        ultimos = conn.execute(
            """
            SELECT
                id,
                to_char(fecha_carga, 'YYYY-MM-DD HH24:MI') AS fecha,
                vocero,
                plataforma,
                tematica,
                formato,
                barrio,
                COALESCE(comuna, 'CABA') AS comuna,
                COALESCE(evento, '') AS evento,
                titulo,
                vistas,
                alcance,
                COALESCE(compartidos, 0) AS compartidos,
                retencion_pct,
                interacciones,
                COALESCE(engagement_pct, 0) AS engagement_pct,
                COALESCE(viralidad_pct, 0) AS viralidad_pct,
                COALESCE(diagnostico_ia, '') AS diagnostico_ia
            FROM metricas
            ORDER BY id DESC
            LIMIT 50;
            """
        ).fetchall()

    matriz_cruce = [
        {
            "clave": f"{r[0]} · {r[1]}",
            "tematica": r[0],
            "formato": r[1],
            "piezas": r[2],
            "vistas": int(r[3]),
            "alcance": int(r[4]),
            "retencion_pct": float(r[5]),
            "interacciones": int(r[6]),
            "engagement_promedio": float(r[7]),
            "viralidad_promedio": float(r[8]),
        }
        for r in rows
    ]

    ultimos_registros = [
        {
            "id": u[0],
            "fecha": u[1],
            "vocero": u[2],
            "plataforma": u[3],
            "tematica": u[4],
            "formato": u[5],
            "barrio": u[6],
            "comuna": u[7],
            "evento": u[8],
            "titulo": u[9],
            "vistas": int(u[10]),
            "alcance": int(u[11]),
            "compartidos": int(u[12]),
            "retencion_pct": float(u[13]),
            "interacciones": int(u[14]),
            "tasa_engagement": float(u[15]),
            "tasa_viralidad": float(u[16]),
            "diagnostico_ia": u[17],
        }
        for u in ultimos
    ]

    return {
        "matriz_cruce": matriz_cruce,
        "ultimos_registros": ultimos_registros,
        "comunas_caba": COMUNAS_CABA,
    }


class MetricaManualIn(BaseModel):
    vocero: str = "Eduardo"
    plataforma: str = "Instagram"
    tematica: str = "Movilidad Urbana"
    formato: str = "Dato Corto"
    barrio: str = "Palermo"
    comuna: str = "Comuna 14"
    evento: str = ""
    titulo: str = ""
    vistas: int = 0
    alcance: int = 0
    compartidos: int = 0
    retencion_pct: float = 0.0
    interacciones: int = 0


@app.post("/api/metricas")
def crear_metrica_manual(item: MetricaManualIn):
    init_db()
    vistas = item.vistas if item.vistas > 0 else item.alcance
    alcance = item.alcance if item.alcance > 0 else vistas
    comuna = _infer_comuna(item.barrio, item.comuna)
    eng_pct, vir_pct = _compute_rates(vistas, alcance, item.compartidos, item.interacciones)

    with get_conn() as conn:
        row = conn.execute(
            """
            INSERT INTO metricas (
                vocero, plataforma, tematica, formato, barrio, comuna, evento,
                titulo, vistas, alcance, compartidos, retencion_pct,
                interacciones, engagement_pct, viralidad_pct
            ) VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s)
            RETURNING id;
            """,
            (
                item.vocero.strip() or "Eduardo",
                item.plataforma.strip() or "Instagram",
                item.tematica.strip() or "Movilidad Urbana",
                item.formato.strip() or "Dato Corto",
                item.barrio.strip() or "Palermo",
                comuna,
                item.evento.strip(),
                item.titulo.strip()[:240],
                vistas,
                alcance,
                item.compartidos,
                item.retencion_pct,
                item.interacciones,
                eng_pct,
                vir_pct,
            ),
        ).fetchone()
    return {"id": row[0], "engagement_pct": eng_pct, "viralidad_pct": vir_pct}


@app.put("/api/metricas/{video_id}")
def actualizar_metrica(video_id: int, item: MetricaManualIn):
    init_db()
    vistas = item.vistas if item.vistas > 0 else item.alcance
    alcance = item.alcance if item.alcance > 0 else vistas
    comuna = _infer_comuna(item.barrio, item.comuna)
    eng_pct, vir_pct = _compute_rates(vistas, alcance, item.compartidos, item.interacciones)

    with get_conn() as conn:
        cur = conn.execute(
            """
            UPDATE metricas SET
                vocero = %s,
                plataforma = %s,
                tematica = %s,
                formato = %s,
                barrio = %s,
                comuna = %s,
                evento = %s,
                titulo = %s,
                vistas = %s,
                alcance = %s,
                compartidos = %s,
                retencion_pct = %s,
                interacciones = %s,
                engagement_pct = %s,
                viralidad_pct = %s
            WHERE id = %s;
            """,
            (
                item.vocero.strip() or "Eduardo",
                item.plataforma.strip() or "Instagram",
                item.tematica.strip() or "Movilidad Urbana",
                item.formato.strip() or "Dato Corto",
                item.barrio.strip() or "Palermo",
                comuna,
                item.evento.strip(),
                item.titulo.strip()[:240],
                vistas,
                alcance,
                item.compartidos,
                item.retencion_pct,
                item.interacciones,
                eng_pct,
                vir_pct,
                video_id,
            ),
        )
        if cur.rowcount == 0:
            raise HTTPException(status_code=404, detail="Registro no encontrado")
    return {"id": video_id, "updated": True, "engagement_pct": eng_pct, "viralidad_pct": vir_pct}


@app.delete("/api/metricas/{video_id}")
def borrar_metrica(video_id: int):
    init_db()
    with get_conn() as conn:
        cur = conn.execute("DELETE FROM metricas WHERE id = %s;", (video_id,))
        if cur.rowcount == 0:
            raise HTTPException(status_code=404, detail="Registro no encontrado")
    return {"id": video_id, "deleted": True}


def _detect_platform_and_map_row(row: Dict[str, Any], defaults: Dict[str, str]) -> Dict[str, Any]:
    keys_lower = {k.strip().lower() for k in row.keys() if k}

    if {"video title", "total views"} & keys_lower or "watched full video (%)" in keys_lower:
        plat = "TikTok"
        titulo = str(_pick_col(row, ["video title", "title", "video link"], "")).strip()
        vistas = _parse_int(_pick_col(row, ["total views", "video views", "views"], 0))
        alcance = _parse_int(_pick_col(row, ["reach", "unique viewers"], vistas))
        likes = _parse_int(_pick_col(row, ["total likes", "likes"], 0))
        comments = _parse_int(_pick_col(row, ["total comments", "comments"], 0))
        shares = _parse_int(_pick_col(row, ["total shares", "shares"], 0))
        inter = likes + comments + shares
        ret = _parse_float(_pick_col(row, ["watched full video (%)", "average watch time"], 0))
    elif {"reproducciones", "alcance"} & keys_lower or "identificador de publicación" in keys_lower or "identificador de publicacion" in keys_lower:
        plat = "Instagram"
        titulo = str(_pick_col(row, ["descripción", "descripcion", "título", "titulo", "mensaje"], "")).strip()
        vistas = _parse_int(_pick_col(row, ["reproducciones", "vistas", "views", "plays"], 0))
        alcance = _parse_int(_pick_col(row, ["alcance", "reach"], vistas))
        likes = _parse_int(_pick_col(row, ["me gusta", "likes"], 0))
        comments = _parse_int(_pick_col(row, ["comentarios", "comments"], 0))
        shares = _parse_int(_pick_col(row, ["veces que se compartió", "veces que se compartio", "compartidos", "shares"], 0))
        saves = _parse_int(_pick_col(row, ["guardados", "saves"], 0))
        inter_raw = _parse_int(_pick_col(row, ["interacciones con el contenido", "interacciones"], 0))
        inter = inter_raw if inter_raw > 0 else (likes + comments + shares + saves)
        ret = _parse_float(_pick_col(row, ["retención", "retencion", "porcentaje promedio reproducido"], 0))
    elif "vistas" in keys_lower and ("título del video" in keys_lower or "titulo del video" in keys_lower or "watch time (hours)" in keys_lower):
        plat = "YouTube"
        titulo = str(_pick_col(row, ["título del video", "titulo del video", "video title", "title"], "")).strip()
        vistas = _parse_int(_pick_col(row, ["vistas", "views"], 0))
        alcance = _parse_int(_pick_col(row, ["impresiones", "impressions", "reach"], vistas))
        likes = _parse_int(_pick_col(row, ["me gusta", "likes"], 0))
        comments = _parse_int(_pick_col(row, ["comentarios", "comments"], 0))
        shares = _parse_int(_pick_col(row, ["compartidos", "shares"], 0))
        inter = likes + comments + shares
        ret = _parse_float(_pick_col(row, ["porcentaje promedio visto (%)", "average percentage viewed (%)"], 0))
    else:
        plat = str(_pick_col(row, ["plataforma", "platform", "red"], defaults["plataforma"])).strip() or defaults["plataforma"]
        titulo = str(_pick_col(row, ["titulo", "título", "title", "descripcion", "caption"], "")).strip()
        vistas = _parse_int(_pick_col(row, ["vistas", "views", "reproducciones", "plays"], 0))
        alcance = _parse_int(_pick_col(row, ["alcance", "reach", "impresiones"], vistas))
        shares = _parse_int(_pick_col(row, ["compartidos", "shares"], 0))
        inter = _parse_int(_pick_col(row, ["interacciones", "interactions", "engagement", "likes"], shares))
        ret = _parse_float(_pick_col(row, ["retencion_pct", "retencion", "retention"], 0))

    vocero = str(_pick_col(row, ["vocero", "speaker", "autor"], defaults["vocero"])).strip() or defaults["vocero"]
    tematica = str(_pick_col(row, ["tematica", "temática", "tema", "topic", "eje"], defaults["tematica"])).strip() or defaults["tematica"]
    formato = str(_pick_col(row, ["formato", "format", "tipo"], defaults["formato"])).strip() or defaults["formato"]
    barrio = str(_pick_col(row, ["barrio", "zona"], defaults["barrio"])).strip() or defaults["barrio"]
    comuna_raw = str(_pick_col(row, ["comuna"], defaults["comuna"])).strip()
    comuna = _infer_comuna(barrio, comuna_raw)
    evento = str(_pick_col(row, ["evento", "coyuntura", "hito"], defaults["evento"])).strip()

    eng_exp = _parse_float(_pick_col(row, ["engagement_pct", "engagement (%)"], 0))
    vir_exp = _parse_float(_pick_col(row, ["viralidad_pct", "viralidad (%)"], 0))
    eng_pct, vir_pct = _compute_rates(vistas, alcance, shares, inter, eng_exp, vir_exp)

    return {
        "vocero": vocero,
        "plataforma": plat,
        "tematica": tematica,
        "formato": formato,
        "barrio": barrio,
        "comuna": comuna,
        "evento": evento,
        "titulo": titulo[:240],
        "vistas": vistas,
        "alcance": alcance,
        "compartidos": shares,
        "retencion_pct": ret,
        "interacciones": inter,
        "engagement_pct": eng_pct,
        "viralidad_pct": vir_pct,
    }


async def _process_csv_upload(
    file: UploadFile,
    vocero: str,
    plataforma: str,
    tematica: str,
    formato: str,
    barrio: str,
    comuna: str,
    evento: str,
) -> Dict[str, Any]:
    init_db()
    content = await file.read()
    text = content.decode("utf-8-sig", errors="replace")
    sample = text[:2048]
    try:
        dialect = csv.Sniffer().sniff(sample, delimiters=",;\t")
    except csv.Error:
        dialect = csv.excel

    reader = csv.DictReader(io.StringIO(text), delimiter=dialect.delimiter)
    defaults = {
        "vocero": vocero,
        "plataforma": plataforma,
        "tematica": tematica,
        "formato": formato,
        "barrio": barrio,
        "comuna": comuna,
        "evento": evento,
    }
    insertados = 0
    plataformas_detectadas = set()

    with get_conn() as conn:
        for row in reader:
            if not any(v and str(v).strip() for v in row.values()):
                continue
            item = _detect_platform_and_map_row(row, defaults)
            plataformas_detectadas.add(item["plataforma"])
            conn.execute(
                """
                INSERT INTO metricas (
                    vocero, plataforma, tematica, formato, barrio, comuna, evento,
                    titulo, vistas, alcance, compartidos, retencion_pct,
                    interacciones, engagement_pct, viralidad_pct
                ) VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s);
                """,
                (
                    item["vocero"], item["plataforma"], item["tematica"], item["formato"],
                    item["barrio"], item["comuna"], item["evento"], item["titulo"],
                    item["vistas"], item["alcance"], item["compartidos"], item["retencion_pct"],
                    item["interacciones"], item["engagement_pct"], item["viralidad_pct"],
                ),
            )
            insertados += 1

    if insertados == 0:
        raise HTTPException(status_code=400, detail="El CSV no contenía filas válidas.")

    return {
        "insertados": insertados,
        "registros_procesados": insertados,
        "plataformas": sorted(plataformas_detectadas),
        "timestamp": datetime.now(timezone.utc).isoformat(),
    }


@app.post("/api/upload-csv")
async def upload_csv(
    file: UploadFile = File(...),
    vocero: str = Form("Eduardo"),
    plataforma: str = Form("Instagram"),
    tematica: str = Form("Gestión Cultural"),
    formato: str = Form("Encuesta Callejera"),
    barrio: str = Form("Palermo"),
    comuna: str = Form("Comuna 14"),
    evento: str = Form(""),
):
    return await _process_csv_upload(file, vocero, plataforma, tematica, formato, barrio, comuna, evento)


@app.post("/api/ingesta-csv")
async def ingesta_csv(
    file: UploadFile = File(...),
    vocero: str = Form("Eduardo"),
    plataforma: str = Form("Instagram"),
    tematica: str = Form("Gestión Cultural"),
    formato: str = Form("Encuesta Callejera"),
    barrio: str = Form("Palermo"),
    comuna: str = Form("Comuna 14"),
    evento: str = Form(""),
):
    return await _process_csv_upload(file, vocero, plataforma, tematica, formato, barrio, comuna, evento)


class AnalisisRequest(BaseModel):
    registro: Optional[Dict[str, Any]] = None
    contexto: Optional[str] = None
    comuna: Optional[str] = None
    barrio: Optional[str] = None
    evento: Optional[str] = None


async def _run_analisis_pieza(
    reg: Dict[str, Any],
    contexto: str,
    comuna_override: Optional[str] = None,
    barrio_override: Optional[str] = None,
    evento_override: Optional[str] = None,
) -> Dict[str, Any]:
    tematica = reg.get("tematica", "Gestión Cultural")
    formato = reg.get("formato", "Encuesta Callejera")
    barrio = barrio_override or reg.get("barrio", "Palermo")
    comuna = comuna_override or reg.get("comuna") or _infer_comuna(barrio)
    evento = evento_override if evento_override is not None else reg.get("evento", "")
    plataforma = reg.get("plataforma", "Instagram")
    vistas = _parse_int(reg.get("vistas", 0))
    alcance = _parse_int(reg.get("alcance", vistas))
    retencion = _parse_float(reg.get("retencion_pct", 0))
    compartidos = _parse_int(reg.get("compartidos", 0))
    interacciones = _parse_int(reg.get("interacciones", 0))
    eng_pct, vir_pct = _compute_rates(
        vistas, alcance, compartidos, interacciones,
        _parse_float(reg.get("engagement_pct", reg.get("tasa_engagement", 0))),
        _parse_float(reg.get("viralidad_pct", reg.get("tasa_viralidad", 0))),
    )

    prompt = (
        "Actuá como asesor de comunicación política urbana y analista de video corto en CABA "
        "(tono técnico, sobrio, propositivo, orientado a gestión, retención y debate público).\n"
        f"Datos de la pieza: plataforma={plataforma}, comuna={comuna}, barrio={barrio}, "
        f"evento_coyuntura={evento or 'General'}, temática={tematica}, formato={formato}, "
        f"vistas={vistas}, alcance={alcance}, retención={retencion}%, "
        f"engagement={eng_pct}%, viralidad={vir_pct}%.\n"
        f"Contexto adicional: {contexto or 'Territorio y gestión en CABA'}.\n"
        "Entregá en español:\n"
        "1) Diagnóstico breve de retención, hook (primeros 3 segundos), engagement y viralidad.\n"
        "2) Guion corto bajo estructura G-D-P-C (Gancho, Desarrollo/Dato, Propuesta/Gestión, Cierre/Collab).\n"
        "3) Idea concreta de colaboración (Collab) con referente o espacio afín en CABA.\n"
        "4) Borrador de hilo breve (3 tuits) para X sobre la misma pieza o coyuntura."
    )

    audio_res = _download_and_transcribe_audio(url)
    if not audio_res.get("ok") or not (audio_res.get("transcripcion") or "").strip():
        return {
            "url": url,
            "comuna": comuna,
            "barrio": barrio,
            "evento": evento,
            "transcripcion_ok": False,
            "transcripcion": "",
            "error_audio": audio_res.get("error") or "bloqueo-antibot-o-sin-audio",
            "metadatos": {
                "titulo": data["titulo"],
                "creador": data["uploader"],
                "duracion_seg": data["duracion_seg"],
                "vistas_publicas": data["vistas_publicas"],
                "likes_publicos": data["likes_publicos"],
                "comentarios_publicos": data["comentarios_publicos"],
                "extraccion_nota": data["extraccion_nota"],
            },
            "analisis": f"Sin transcripción real: {audio_res.get('error') or 'sin-audio'}. No se generó análisis inventado.",
        }

    prompt = prompt + f"\nTranscripción real del audio ({audio_res['motor']}): {audio_res['transcripcion']}\n"
    texto_ia, err = await _call_gemini(prompt)
    if err or not texto_ia:
        creador = data.get("uploader") or "sin dato"
        titulo = data.get("titulo") or req.contexto or "Pieza sin título"
        contexto_txt = (req.contexto or "").strip()
        evento_txt = evento or "coyuntura general"
        texto_ia = (
            f"Fallback local (Gemini no disponible: {str(err).splitlines()[0] if err else 'sin respuesta'})\n\n"
            f"1) Valoración rápida (1-10)\n"
            f"Gancho: 6 | Claridad: 6 | Viralidad: {1 if vir_pct == 0 else 5} | Anclaje CABA: 7\n\n"
            f"2) Lectura directa\n"
            f"Pieza de {creador} en {barrio} ({comuna}) sobre {tematica} ({evento_txt}). "
            f"Vistas: {vistas}, compartidos: {compartidos}, engagement est.: {eng_pct}%, viralidad est.: {vir_pct}%. "
            f"Si el arranque no muestra el problema en 3 segundos, se cae antes de llegar al dato.\n\n"
            f"3) G-D-P-C\n"
            f"G: {contexto_txt or f'Mirá qué pasa hoy en {barrio} con {tematica}.'}\n"
            f"D: {titulo} (referencia {data.get('duracion_seg') or 0}s).\n"
            f"P: Pedir dato público, responsable del área y plazo concreto en {comuna}.\n"
            f"C: Cerrar con pregunta corta a vecinos de {barrio} para sumar casos.\n\n"
            f"Collab: Cruzar con referente barrial o técnico de {comuna} en formato dúo/stitch.\n\n"
            f"Hilo X:\n"
            f"1/3 {barrio} ({comuna}): {contexto_txt or titulo}.\n"
            f"2/3 Con {vistas} vistas y {eng_pct}% de engagement, el tema importa; falta fricción verificable.\n"
            f"3/3 ¿Qué esquina de {barrio} habría que revisar primero?"
        )
    if texto_ia:
        return {"guion": texto_ia, "motor": f"gemini:{GEMINI_MODEL}"}

    nota = f"(Fallback local: {err})\n\n" if err else ""
    guion_base = (
        f"{nota}"
        f"**Diagnóstico ({plataforma} · {comuna} / {barrio}{f' · {evento}' if evento else ''}):** "
        f"Con {vistas} vistas, {retencion}% de retención, {eng_pct}% de engagement y {vir_pct}% de viralidad en {formato}, "
        f"conviene abrir con un dato concreto o hecho verificable de {barrio} en los primeros 2-3 segundos.\n\n"
        f"**Guion G-D-P-C ({tematica}):**\n"
        f"- **G (Gancho):** Dato o situación concreta de {tematica} en {barrio}{f' a raíz de {evento}' if evento else ''}.\n"
        f"- **D (Desarrollo):** Qué funciona hoy, qué falla en la gestión y qué evidencia lo muestra.\n"
        f"- **P (Propuesta):** Medida concreta y viable para {comuna} / CABA.\n"
        f"- **C (Cierre / Collab):** Pregunta directa a vecinos o cruce con referente territorial/técnico."
    )
    return {"guion": guion_base, "motor": "heuristic-v2"}


@app.post("/api/analizar")
async def analizar_pieza(req: AnalisisRequest):
    return await _run_analisis_pieza(
        req.registro or {},
        req.contexto or "",
        req.comuna,
        req.barrio,
        req.evento,
    )


@app.post("/api/analizar/{video_id}")
async def analizar_por_id(
    video_id: int,
    guion_resumen: str = Form(""),
    comuna: Optional[str] = Form(None),
    barrio: Optional[str] = Form(None),
    evento: Optional[str] = Form(None),
):
    init_db()
    with get_conn() as conn:
        row = conn.execute(
            """
            SELECT
                id, vocero, plataforma, tematica, formato, barrio,
                COALESCE(comuna, 'Comuna 14'), COALESCE(evento, ''),
                titulo, vistas, alcance, COALESCE(compartidos, 0),
                retencion_pct, interacciones,
                COALESCE(engagement_pct, 0), COALESCE(viralidad_pct, 0)
            FROM metricas WHERE id = %s;
            """,
            (video_id,),
        ).fetchone()

    if not row:
        raise HTTPException(status_code=404, detail="Registro no encontrado")

    reg = {
        "id": row[0],
        "vocero": row[1],
        "plataforma": row[2],
        "tematica": row[3],
        "formato": row[4],
        "barrio": row[5],
        "comuna": row[6],
        "evento": row[7],
        "titulo": row[8],
        "vistas": int(row[9]),
        "alcance": int(row[10]),
        "compartidos": int(row[11]),
        "retencion_pct": float(row[12]),
        "interacciones": int(row[13]),
        "engagement_pct": float(row[14]),
        "viralidad_pct": float(row[15]),
    }

    res = await _run_analisis_pieza(reg, guion_resumen, comuna, barrio, evento)
    diag_payload = json.dumps(
        {
            "puntaje_impacto": 8,
            "diagnostico": res["guion"],
            "gancho_mejorado": f"Dato/hecho en {barrio or reg['barrio']} en los primeros 3s ({res['motor']})",
            "estrategia_collab": "Cruce con referente territorial o técnico en CABA + hilo en X",
        },
        ensure_ascii=False,
    )
    with get_conn() as conn:
        conn.execute(
            "UPDATE metricas SET diagnostico_ia = %s WHERE id = %s;",
            (diag_payload, video_id),
        )
    return {"id": video_id, **res}



COOKIE_FILE_PATH = "/app/cookies/ig.txt"

def _cookie_args(url: str) -> list[str]:
    import os, shutil, tempfile
    if "instagram.com" not in url:
        return []
    if not os.path.isfile(COOKIE_FILE_PATH) or os.path.getsize(COOKIE_FILE_PATH) <= 50:
        return []
    try:
        fd, tmp_cookie = tempfile.mkstemp(prefix="warroom_ig_", suffix=".txt", dir="/tmp")
        os.close(fd)
        shutil.copyfile(COOKIE_FILE_PATH, tmp_cookie)
        return ["--cookies", tmp_cookie]
    except OSError:
        return []

def _transcribe_with_groq(mp3_path: str) -> tuple[str, str]:
    import os
    api_key = os.getenv("GROQ_API_KEY", "").strip()
    if not api_key:
        return "", "sin-groq-key"
    try:
        with httpx.Client(timeout=60.0) as client:
            with open(mp3_path, "rb") as f:
                resp = client.post(
                    "https://api.groq.com/openai/v1/audio/transcriptions",
                    headers={"Authorization": f"Bearer {api_key}"},
                    files={"file": ("audio.mp3", f, "audio/mpeg")},
                    data={"model": "whisper-large-v3-turbo", "language": "es", "response_format": "json"},
                )
        if resp.status_code == 200:
            txt = (resp.json().get("text") or "").strip()
            return (txt, "groq-whisper") if txt else ("", "groq-vacio")
        return "", f"groq-http-{resp.status_code}"
    except Exception as exc:
        return "", f"groq-err:{_sanitize_error(exc)[:60]}"

def _transcribe_with_gemini_audio(mp3_path: str) -> tuple[str, str]:
    import base64, os
    api_key = os.getenv("GEMINI_API_KEY", "").strip()
    model = os.getenv("GEMINI_MODEL", "gemini-2.5-flash").strip()
    if not api_key:
        return "", "sin-gemini-key"
    try:
        size = os.path.getsize(mp3_path)
        if size == 0 or size > 18 * 1024 * 1024:
            return "", "audio-tamanio-invalido"
        b64 = base64.b64encode(open(mp3_path, "rb").read()).decode("ascii")
        endpoint = f"https://generativelanguage.googleapis.com/v1beta/models/{model}:generateContent?key={api_key}"
        payload = {
            "contents": [{
                "parts": [
                    {"inline_data": {"mime_type": "audio/mpeg", "data": b64}},
                    {"text": "Transcribí exactamente lo que se dice en este audio en español. Solo la transcripción literal, sin comentarios ni formato extra."}
                ]
            }]
        }
        with httpx.Client(timeout=90.0) as client:
            resp = client.post(endpoint, json=payload)
        if resp.status_code == 200:
            cands = resp.json().get("candidates") or []
            parts = ((cands[0].get("content") or {}).get("parts") or []) if cands else []
            txt = " ".join((p.get("text") or "").strip() for p in parts).strip()
            return (txt, f"gemini-audio:{model}") if txt else ("", "gemini-audio-vacio")
        return "", f"gemini-audio-http-{resp.status_code}"
    except Exception as exc:
        return "", f"gemini-audio-err:{_sanitize_error(exc)[:60]}"

def _download_and_transcribe_audio(url: str) -> dict[str, Any]:
    import os, tempfile, uuid
    tmpdir = tempfile.gettempdir()
    base = os.path.join(tmpdir, f"wr_{uuid.uuid4().hex}")
    raw_tpl = f"{base}.%(ext)s"
    mp3_path = f"{base}.mp3"
    out = {"ok": False, "transcripcion": "", "motor": "ninguno", "error": ""}
    relay_url = os.getenv("AUDIO_FETCHER_URL", "").strip().rstrip("/")
    relay_token = os.getenv("AUDIO_FETCHER_TOKEN", "").strip()
    if relay_url and not relay_url.startswith("https://TU_RELAY_REAL"):
        try:
            headers = {"X-Relay-Token": relay_token} if relay_token else {}
            with httpx.Client(timeout=105.0) as client:
                r = client.post(f"{relay_url}/extract-audio", json={"url": url}, headers=headers)
            if r.status_code != 200:
                out["error"] = f"Relay HTTP {r.status_code}: {r.text[:140]}"
                return out
            payload = r.json()
            b64_audio = (payload.get("audio_mp3_b64") or "").strip()
            if not payload.get("ok") or not b64_audio:
                out["error"] = "Relay sin audio_mp3_b64"
                return out
            import base64
            with open(mp3_path, "wb") as f:
                f.write(base64.b64decode(b64_audio))
            txt, motor = _transcribe_with_groq(mp3_path)
            if not txt:
                txt, motor = _transcribe_with_gemini_audio(mp3_path)
            if not txt:
                out["error"] = f"Audio de relay sin transcripción ({motor})"
                return out
            out["ok"] = True
            out["transcripcion"] = txt
            out["motor"] = motor
            return out
        except Exception as exc:
            out["error"] = f"Error relay: {_sanitize_error(exc)[:140]}"
            return out

    try:
        base_cmd = [
            "yt-dlp",
            "--no-warnings",
            "--no-playlist",
            "-f", "bestaudio/best",
            "-o", raw_tpl,
            url,
        ]
        dl = subprocess.run(base_cmd, capture_output=True, text=True, timeout=60)
        matches = [
            os.path.join(tmpdir, fn)
            for fn in os.listdir(tmpdir)
            if fn.startswith(os.path.basename(base) + ".") and not fn.endswith(".part")
        ]
        if dl.returncode != 0 or not matches:
            cookie_flags = _cookie_args(url)
            if cookie_flags:
                try:
                    fb_cmd = [
                        "yt-dlp",
                        "--no-warnings",
                        "--no-playlist",
                        *cookie_flags,
                        "-f", "bestaudio/best",
                        "-o", raw_tpl,
                        url,
                    ]
                    dl = subprocess.run(fb_cmd, capture_output=True, text=True, timeout=60)
                    matches = [
                        os.path.join(tmpdir, fn)
                        for fn in os.listdir(tmpdir)
                        if fn.startswith(os.path.basename(base) + ".") and not fn.endswith(".part")
                    ]
                finally:
                    if "--cookies" in cookie_flags:
                        idx = cookie_flags.index("--cookies")
                        if idx + 1 < len(cookie_flags):
                            try:
                                os.remove(cookie_flags[idx + 1])
                            except OSError:
                                pass
        if dl.returncode != 0 or not matches:
            err_line = (dl.stderr or dl.stdout or "fallo descarga yt-dlp").strip().splitlines()[-1][:140]
            out["error"] = f"No se pudo descargar el audio ({err_line})"
            return out

        src_media = matches[0]
        ff = subprocess.run(
            ["ffmpeg", "-y", "-i", src_media, "-vn", "-ac", "1", "-ar", "16000", "-b:a", "32k", mp3_path],
            capture_output=True, text=True, timeout=45,
        )
        if ff.returncode != 0 or not os.path.isfile(mp3_path):
            out["error"] = "No se pudo convertir el audio a MP3 con ffmpeg"
            return out

        txt, motor = _transcribe_with_groq(mp3_path)
        if not txt:
            txt, motor = _transcribe_with_gemini_audio(mp3_path)
        if not txt:
            out["error"] = f"Audio descargado pero no se pudo transcribir ({motor})"
            return out

        out["ok"] = True
        out["transcripcion"] = txt
        out["motor"] = motor
        return out
    except subprocess.TimeoutExpired:
        out["error"] = "Timeout descargando o convirtiendo el audio"
        return out
    except Exception as exc:
        out["error"] = f"Error de audio: {_sanitize_error(exc)[:120]}"
        return out
    finally:
        import glob, time
        now = time.time()
        for cf in glob.glob("/tmp/warroom_ig_*.txt"):
            try:
                if now - os.path.getmtime(cf) > 300:
                    os.remove(cf)
            except OSError:
                pass
        for fn in os.listdir(tmpdir):
            if fn.startswith(os.path.basename(base)):
                try:
                    os.remove(os.path.join(tmpdir, fn))
                except OSError:
                    pass

def _extract_video_metadata(url: str) -> Dict[str, Any]:
    meta: Dict[str, Any] = {
        "titulo": "",
        "duracion_seg": 0,
        "vistas_publicas": 0,
        "likes_publicos": 0,
        "comentarios_publicos": 0,
        "uploader": "",
        "extraccion_nota": "metadatos-web",
    }

    cmd = [
        "yt-dlp",
        "--no-warnings",
        "--no-playlist",
        *_cookie_args(url),
        "--skip-download",
        "--print",
        "%(title)s\t%(duration)s\t%(view_count)s\t%(like_count)s\t%(comment_count)s\t%(uploader)s",
        url,
    ]
    try:
        proc = subprocess.run(cmd, capture_output=True, text=True, timeout=25)
        if proc.returncode == 0 and proc.stdout.strip():
            last_line = proc.stdout.strip().splitlines()[-1]
            parts = last_line.split("\t")
            if len(parts) >= 6:
                meta["titulo"] = parts[0].strip()
                meta["duracion_seg"] = _parse_int(parts[1])
                meta["vistas_publicas"] = _parse_int(parts[2])
                meta["likes_publicos"] = _parse_int(parts[3])
                meta["comentarios_publicos"] = _parse_int(parts[4])
                meta["uploader"] = parts[5].strip()
                meta["extraccion_nota"] = "yt-dlp"
    except FileNotFoundError:
        meta["extraccion_nota"] = "sin-yt-dlp"
    except Exception as exc:
        meta["extraccion_nota"] = f"yt-dlp-parcial:{_sanitize_error(exc)[:60]}"

    if not meta["titulo"]:
        try:
            with httpx.Client(timeout=10.0, follow_redirects=True, headers={"User-Agent": "Mozilla/5.0"}) as client:
                resp = client.get(url)
                if resp.status_code == 200:
                    m = re.search(r"<title[^>]*>(.*?)</title>", resp.text, re.IGNORECASE | re.DOTALL)
                    if m:
                        meta["titulo"] = re.sub(r"\s+", " ", m.group(1)).strip()[:180]
        except Exception:
            pass

    return meta


def _ytsearch_batch(search_expr: str, limit: int = 4) -> List[Dict[str, Any]]:
    items: List[Dict[str, Any]] = []
    cmd = [
        "yt-dlp",
        "--no-warnings",
        "--flat-playlist",
        "--print",
        "%(id)s\t%(title)s\t%(view_count)s\t%(duration)s\t%(uploader)s",
        f"ytsearch{limit}:{search_expr}",
    ]
    try:
        proc = subprocess.run(cmd, capture_output=True, text=True, timeout=12)
        if proc.returncode == 0 and proc.stdout.strip():
            for line in proc.stdout.strip().splitlines():
                parts = line.split("\t")
                if len(parts) >= 5 and parts[0].strip():
                    vid_id = parts[0].strip()
                    items.append(
                        {
                            "plataforma": "YouTube Shorts",
                            "url": f"https://www.youtube.com/shorts/{vid_id}",
                            "titulo": parts[1].strip(),
                            "vistas": _parse_int(parts[2]),
                            "duracion_seg": _parse_int(parts[3]),
                            "creador": parts[4].strip(),
                            "consulta": search_expr,
                        }
                    )
    except Exception:
        pass
    return items


def _extraer_keywords(query: str) -> List[str]:
    stop = {
        "de", "del", "la", "las", "el", "los", "y", "e", "o", "u",
        "en", "por", "para", "con", "sin", "un", "una", "unos", "unas",
        "caba", "buenos", "aires", "argentina", "comuna", "barrio", "shorts",
    }
    tokens = re.findall(r"[a-zA-ZáéíóúÁÉÍÓÚñÑ0-9]+", query.lower())
    kws: List[str] = []
    for t in tokens:
        if len(t) >= 4 and t not in stop and t not in kws:
            kws.append(t)
    return kws[:3]


def _search_viral_shorts(query: str, limit: int = 6) -> List[Dict[str, Any]]:
    kws = _extraer_keywords(query)
    candidatos: List[str] = []
    for kw in kws[:2]:
        candidatos.append(f"{kw} CABA shorts")
        candidatos.append(f"{kw} Buenos Aires shorts")
    if kws:
        candidatos.append(f"{kws[0]} Argentina")

    vistos_url = set()
    acumulados: List[Dict[str, Any]] = []

    for expr in candidatos:
        if len(acumulados) >= limit:
            break
        for item in _ytsearch_batch(expr, limit=4):
            u = item["url"]
            if u not in vistos_url:
                vistos_url.add(u)
                acumulados.append(item)
                if len(acumulados) >= limit:
                    break

    acumulados.sort(key=lambda x: x.get("vistas", 0), reverse=True)
    return acumulados[:limit]

class SnapshotManualIn(BaseModel):
    url: str
    metrica_id: Optional[int] = None
    fuente: str = "manual"
    vistas: Optional[int] = None
    alcance: Optional[int] = None
    me_gusta: Optional[int] = None
    comentarios: Optional[int] = None
    compartidos: Optional[int] = None
    guardados: Optional[int] = None
    duracion_seg: Optional[int] = None
    confianza: str = "alta"


def _url_hash(url: str) -> str:
    return hashlib.sha256(url.strip().encode("utf-8")).hexdigest()[:16]


def _metric_item(value: Optional[int], source: str) -> Dict[str, Any]:
    available = value is not None and value >= 0
    return {
        "valor": value if available else None,
        "origen": source if available else "no_disponible",
        "disponible": available,
    }


def _compute_traction_from_history(
    url_hash: str,
    likes: Optional[int],
    comments: Optional[int],
    views: Optional[int],
    shares: Optional[int],
) -> Dict[str, Any]:
    ratio_cl = round(comments / likes, 4) if (comments is not None and likes and likes > 0) else None
    interactions_total = sum(v for v in (likes, comments, shares) if v is not None and v >= 0)
    engagement_real_pct = (
        round((interactions_total / views) * 100.0, 2)
        if (views is not None and views > 0)
        else None
    )

    delta_likes = None
    delta_comments = None
    velocidad_hora = None

    with get_conn() as conn:
        row = conn.execute(
            """
            SELECT me_gusta, comentarios, captured_at
            FROM metricas_snapshots
            WHERE url_hash = %s
            ORDER BY captured_at DESC
            LIMIT 1
            """,
            (url_hash,),
        ).fetchone()

    if row:
        prev_likes, prev_comments, prev_ts = row
        if likes is not None and prev_likes is not None:
            delta_likes = likes - prev_likes
        if comments is not None and prev_comments is not None:
            delta_comments = comments - prev_comments
        if prev_ts is not None and delta_likes is not None:
            now_ts = datetime.now(timezone.utc)
            if prev_ts.tzinfo is None:
                prev_ts = prev_ts.replace(tzinfo=timezone.utc)
            hours = max((now_ts - prev_ts).total_seconds() / 3600.0, 0.25)
            velocidad_hora = round(delta_likes / hours, 2)

    return {
        "ratio_comentarios_likes": ratio_cl,
        "engagement_real_pct": engagement_real_pct,
        "delta_likes_prev": delta_likes,
        "delta_comments_prev": delta_comments,
        "velocidad_hora": velocidad_hora,
    }


def _save_metric_snapshot(
    url: str,
    fuente: str,
    vistas: Optional[int],
    me_gusta: Optional[int],
    comentarios: Optional[int],
    compartidos: Optional[int],
    guardados: Optional[int],
    alcance: Optional[int],
    duracion_seg: Optional[int],
    confianza: str,
    metrica_id: Optional[int] = None,
) -> int:
    uh = _url_hash(url)
    with get_conn() as conn:
        row = conn.execute(
            """
            INSERT INTO metricas_snapshots (
                metrica_id, url, url_hash, fuente, vistas, me_gusta,
                comentarios, compartidos, guardados, alcance, duracion_seg, confianza
            )
            VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s)
            RETURNING id
            """,
            (
                metrica_id, url.strip(), uh, fuente, vistas, me_gusta,
                comentarios, compartidos, guardados, alcance, duracion_seg, confianza,
            ),
        ).fetchone()
    return int(row[0])


def _clean_spanish_copy(text: str, has_duration: bool = True) -> str:
    replacements = {
        "Dejámeme": "Dejame",
        "vamos naturalizar": "vamos a naturalizar",
        "dejamelo": "dejámelo",
        "que ya no sorpresa": "que ya no sorprenden",
        "ya no sorpresa": "ya no sorprenden",
        "DATos": "DATOS",
        "no anda": "no funciona",
    }
    out = text
    for bad, good in replacements.items():
        out = out.replace(bad, good)
    out = re.sub(r"\bque ya no sorpres[a-z]*\b", "que ya no sorprenden", out, flags=re.IGNORECASE)
    if not has_duration:
        out = re.sub(r"\(\s*\d+\s*[-–]\s*\d+\s*s(?:eg)?\s*\)", "(sin marca de tiempo)", out, flags=re.IGNORECASE)
        out = re.sub(r"\b\d{1,2}:\d{2}\b", "N/D", out)
    return out


class UrlAnalisisRequest(BaseModel):
    url: str
    comuna: Optional[str] = "Comuna 14"
    barrio: Optional[str] = "Palermo"
    evento: Optional[str] = ""
    tematica: Optional[str] = "Movilidad Urbana"
    vistas_manuales: Optional[int] = None
    retencion_manual_pct: Optional[float] = None
    compartidos_manuales: Optional[int] = None
    interacciones_manuales: Optional[int] = None
    me_gusta_manuales: Optional[int] = None
    comentarios_manuales: Optional[int] = None
    guardados_manuales: Optional[int] = None
    alcance_manual: Optional[int] = None
    tono: str = "cronico"
    contexto: Optional[str] = None


@app.post("/api/analizar-url")
async def analizar_url(req: UrlAnalisisRequest):
    url = req.url.strip()
    if not (url.startswith("http://") or url.startswith("https://")):
        raise HTTPException(status_code=400, detail="Ingresá una URL válida con http:// o https://")

    data = _extract_video_metadata(url)
    audio_res = _download_and_transcribe_audio(url)
    transcripcion = (audio_res.get("transcripcion") or "").strip()
    if not (audio_res.get("ok") or audio_res.get("transcripcion_ok")) or not transcripcion:
        raise HTTPException(
            status_code=422,
            detail={
                "error": "No se pudo obtener transcripción real del enlace",
                "motivo": audio_res.get("error") or "bloqueo-antibot-o-sin-audio",
                "fuente": data.get("extraccion_nota", "metadatos-web"),
            },
        )

    src_note = data.get("extraccion_nota", "scraper")
    vistas = req.vistas_manuales if req.vistas_manuales is not None else (data.get("vistas_publicas") or None)
    vistas_src = "manual" if req.vistas_manuales is not None else src_note

    likes = req.me_gusta_manuales if req.me_gusta_manuales is not None else (data.get("likes_publicos") or None)
    likes_src = "manual" if req.me_gusta_manuales is not None else src_note

    comments = req.comentarios_manuales if req.comentarios_manuales is not None else (data.get("comentarios_publicos") or None)
    comments_src = "manual" if req.comentarios_manuales is not None else src_note

    shares = req.compartidos_manuales
    shares_src = "manual" if req.compartidos_manuales is not None else "no_disponible"

    saves = req.guardados_manuales
    saves_src = "manual" if req.guardados_manuales is not None else "no_disponible"

    reach = req.alcance_manual
    reach_src = "manual" if req.alcance_manual is not None else "no_disponible"

    dur = data.get("duracion_seg")
    dur_valid = dur if (isinstance(dur, (int, float)) and dur > 0) else None

    faltantes: List[str] = []
    if dur_valid is None:
        faltantes.append("duracion_seg")
    if vistas is None:
        faltantes.append("vistas")
    if shares is None:
        faltantes.append("compartidos")
    if saves is None:
        faltantes.append("guardados")
    if reach is None:
        faltantes.append("alcance")

    confianza = "alta" if len(faltantes) <= 1 else ("media" if len(faltantes) <= 3 else "baja")
    uh = _url_hash(url)
    traccion = _compute_traction_from_history(uh, likes, comments, vistas, shares)

    snapshot_id = _save_metric_snapshot(
        url=url,
        fuente=src_note,
        vistas=vistas,
        me_gusta=likes,
        comentarios=comments,
        compartidos=shares,
        guardados=saves,
        alcance=reach,
        duracion_seg=int(dur_valid) if dur_valid is not None else None,
        confianza=confianza,
    )

    interacciones = (
        req.interacciones_manuales
        if req.interacciones_manuales is not None
        else sum(v for v in (likes, comments, shares) if v is not None and v >= 0)
    )
    retencion = req.retencion_manual_pct or 0.0
    eng_pct = traccion["engagement_real_pct"] if traccion["engagement_real_pct"] is not None else 0.0
    vir_pct = 0.0

    barrio = req.barrio or "Palermo"
    comuna = req.comuna or _infer_comuna(barrio)
    evento = req.evento or ""
    tematica = req.tematica or "Movilidad Urbana"
    tono = (req.tono or "cronico").strip().lower()

    prompt = (
        "Actuá como analista de comunicación urbana en CABA. REGLA ESTRICTA ANTI-ALUCINACIONES:\n"
        "- PROHIBIDO inventar calles, líneas, causas técnicas (ej. NO digas eléctrica/superficie si no está en la transcripción) ni métricas.\n"
        "- PROHIBIDO escribir rangos de segundos o marcas de tiempo (ej. 0-3s, 00:10) cuando duracion_seg es N/D.\n"
        "- Separá SIEMPRE HECHOS VERIFICADOS de INFERENCIAS (marcadas explícitamente).\n"
        "- Revisá gramática y concordancia en español rioplatense antes de responder (nunca frases rotas).\n"
        f"- Registro/tono solicitado: {tono} (denuncia | cronico | explicativo | humor).\n"
        f"URL: {url}\n"
        f"Territorio: comuna={comuna}, barrio={barrio}, evento={evento or 'N/D'}, temática={tematica}\n"
        f"Metadatos: creador={data.get('uploader') or 'N/D'}, título={data.get('titulo') or 'N/D'}, duración={dur_valid if dur_valid is not None else 'N/D'}\n"
        f"Métricas reales: vistas={vistas if vistas is not None else 'N/D'}, me_gusta={likes if likes is not None else 'N/D'}, "
        f"comentarios={comments if comments is not None else 'N/D'}, compartidos={shares if shares is not None else 'N/D'}, "
        f"guardados={saves if saves is not None else 'N/D'}, alcance={reach if reach is not None else 'N/D'}\n"
        f"Campos faltantes: {', '.join(faltantes) if faltantes else 'ninguno'}. Confianza: {confianza}.\n"
        f"Contexto usuario: {req.contexto or 'N/D'}.\n"
        f"Transcripción real ({audio_res.get('motor', 'N/D')}): {transcripcion}\n"
        "Entregá en español:\n"
        "1) HECHOS VERIFICADOS vs INFERENCIAS.\n"
        "2) Escala (1-10) con aclaración de degradación si faltan datos.\n"
        "3) Ajustes recomendados (sin inventar segundos si falta duración).\n"
        "4) Guion G-D-P-C (sin marcas de tiempo si duracion_seg es N/D), propuesta de Collab (sin asumir categoría no verificada) y 3 posts para X (español rioplatense limpio)." 
    )

    texto_ia, err = await _call_gemini(prompt)
    if err or not texto_ia:
        creador = data.get("uploader") or "sin dato"
        titulo = data.get("titulo") or req.contexto or "Pieza sin título"
        contexto_txt = (req.contexto or "").strip()
        evento_txt = evento or "coyuntura general"
        texto_ia = (
            f"Fallback local (Gemini no disponible: {str(err).splitlines()[0] if err else 'sin respuesta'})\n\n"
            f"1) Valoración rápida (1-10)\n"
            f"Gancho: 6 | Claridad: 6 | Viralidad: {1 if vir_pct == 0 else 5} | Anclaje CABA: 7\n\n"
            f"2) Lectura directa\n"
            f"Pieza de {creador} en {barrio} ({comuna}) sobre {tematica} ({evento_txt}). "
            f"Vistas: {vistas}, compartidos: {compartidos}, engagement est.: {eng_pct}%, viralidad est.: {vir_pct}%. "
            f"Si el arranque no muestra el problema en 3 segundos, se cae antes de llegar al dato.\n\n"
            f"3) G-D-P-C\n"
            f"G: {contexto_txt or f'Mirá qué pasa hoy en {barrio} con {tematica}.'}\n"
            f"D: {titulo} (referencia {data.get('duracion_seg') or 0}s).\n"
            f"P: Pedir dato público, responsable del área y plazo concreto en {comuna}.\n"
            f"C: Cerrar con pregunta corta a vecinos de {barrio} para sumar casos.\n\n"
            f"Collab: Cruzar con referente barrial o técnico de {comuna} en formato dúo/stitch.\n\n"
            f"Hilo X:\n"
            f"1/3 {barrio} ({comuna}): {contexto_txt or titulo}.\n"
            f"2/3 Con {vistas} vistas y {eng_pct}% de engagement, el tema importa; falta fricción verificable.\n"
            f"3/3 ¿Qué esquina de {barrio} habría que revisar primero?"
        )
    if texto_ia:
        return {"guion": texto_ia, "motor": f"gemini:{GEMINI_MODEL}"}

    nota = f"(Fallback local: {err})\n\n" if err else ""
    guion_base = (
        f"{nota}"
        f"**Diagnóstico ({plataforma} · {comuna} / {barrio}{f' · {evento}' if evento else ''}):** "
        f"Con {vistas} vistas, {retencion}% de retención, {eng_pct}% de engagement y {vir_pct}% de viralidad en {formato}, "
        f"conviene abrir con un dato concreto o hecho verificable de {barrio} en los primeros 2-3 segundos.\n\n"
        f"**Guion G-D-P-C ({tematica}):**\n"
        f"- **G (Gancho):** Dato o situación concreta de {tematica} en {barrio}{f' a raíz de {evento}' if evento else ''}.\n"
        f"- **D (Desarrollo):** Qué funciona hoy, qué falla en la gestión y qué evidencia lo muestra.\n"
        f"- **P (Propuesta):** Medida concreta y viable para {comuna} / CABA.\n"
        f"- **C (Cierre / Collab):** Pregunta directa a vecinos o cruce con referente territorial/técnico."
    )
    return {"guion": guion_base, "motor": "heuristic-v2"}


@app.post("/api/analizar")
async def analizar_pieza(req: AnalisisRequest):
    return await _run_analisis_pieza(
        req.registro or {},
        req.contexto or "",
        req.comuna,
        req.barrio,
        req.evento,
    )


@app.post("/api/analizar/{video_id}")
async def analizar_por_id(
    video_id: int,
    guion_resumen: str = Form(""),
    comuna: Optional[str] = Form(None),
    barrio: Optional[str] = Form(None),
    evento: Optional[str] = Form(None),
):
    init_db()
    with get_conn() as conn:
        row = conn.execute(
            """
            SELECT
                id, vocero, plataforma, tematica, formato, barrio,
                COALESCE(comuna, 'Comuna 14'), COALESCE(evento, ''),
                titulo, vistas, alcance, COALESCE(compartidos, 0),
                retencion_pct, interacciones,
                COALESCE(engagement_pct, 0), COALESCE(viralidad_pct, 0)
            FROM metricas WHERE id = %s;
            """,
            (video_id,),
        ).fetchone()

    if not row:
        raise HTTPException(status_code=404, detail="Registro no encontrado")

    reg = {
        "id": row[0],
        "vocero": row[1],
        "plataforma": row[2],
        "tematica": row[3],
        "formato": row[4],
        "barrio": row[5],
        "comuna": row[6],
        "evento": row[7],
        "titulo": row[8],
        "vistas": int(row[9]),
        "alcance": int(row[10]),
        "compartidos": int(row[11]),
        "retencion_pct": float(row[12]),
        "interacciones": int(row[13]),
        "engagement_pct": float(row[14]),
        "viralidad_pct": float(row[15]),
    }

    res = await _run_analisis_pieza(reg, guion_resumen, comuna, barrio, evento)
    diag_payload = json.dumps(
        {
            "puntaje_impacto": 8,
            "diagnostico": res["guion"],
            "gancho_mejorado": f"Dato/hecho en {barrio or reg['barrio']} en los primeros 3s ({res['motor']})",
            "estrategia_collab": "Cruce con referente territorial o técnico en CABA + hilo en X",
        },
        ensure_ascii=False,
    )
    with get_conn() as conn:
        conn.execute(
            "UPDATE metricas SET diagnostico_ia = %s WHERE id = %s;",
            (diag_payload, video_id),
        )
    return {"id": video_id, **res}



COOKIE_FILE_PATH = "/app/cookies/ig.txt"

def _cookie_args(url: str) -> list[str]:
    import os, shutil, tempfile
    if "instagram.com" not in url:
        return []
    if not os.path.isfile(COOKIE_FILE_PATH) or os.path.getsize(COOKIE_FILE_PATH) <= 50:
        return []
    try:
        fd, tmp_cookie = tempfile.mkstemp(prefix="warroom_ig_", suffix=".txt", dir="/tmp")
        os.close(fd)
        shutil.copyfile(COOKIE_FILE_PATH, tmp_cookie)
        return ["--cookies", tmp_cookie]
    except OSError:
        return []

def _transcribe_with_groq(mp3_path: str) -> tuple[str, str]:
    import os
    api_key = os.getenv("GROQ_API_KEY", "").strip()
    if not api_key:
        return "", "sin-groq-key"
    try:
        with httpx.Client(timeout=60.0) as client:
            with open(mp3_path, "rb") as f:
                resp = client.post(
                    "https://api.groq.com/openai/v1/audio/transcriptions",
                    headers={"Authorization": f"Bearer {api_key}"},
                    files={"file": ("audio.mp3", f, "audio/mpeg")},
                    data={"model": "whisper-large-v3-turbo", "language": "es", "response_format": "json"},
                )
        if resp.status_code == 200:
            txt = (resp.json().get("text") or "").strip()
            return (txt, "groq-whisper") if txt else ("", "groq-vacio")
        return "", f"groq-http-{resp.status_code}"
    except Exception as exc:
        return "", f"groq-err:{_sanitize_error(exc)[:60]}"

def _transcribe_with_gemini_audio(mp3_path: str) -> tuple[str, str]:
    import base64, os
    api_key = os.getenv("GEMINI_API_KEY", "").strip()
    model = os.getenv("GEMINI_MODEL", "gemini-2.5-flash").strip()
    if not api_key:
        return "", "sin-gemini-key"
    try:
        size = os.path.getsize(mp3_path)
        if size == 0 or size > 18 * 1024 * 1024:
            return "", "audio-tamanio-invalido"
        b64 = base64.b64encode(open(mp3_path, "rb").read()).decode("ascii")
        endpoint = f"https://generativelanguage.googleapis.com/v1beta/models/{model}:generateContent?key={api_key}"
        payload = {
            "contents": [{
                "parts": [
                    {"inline_data": {"mime_type": "audio/mpeg", "data": b64}},
                    {"text": "Transcribí exactamente lo que se dice en este audio en español. Solo la transcripción literal, sin comentarios ni formato extra."}
                ]
            }]
        }
        with httpx.Client(timeout=90.0) as client:
            resp = client.post(endpoint, json=payload)
        if resp.status_code == 200:
            cands = resp.json().get("candidates") or []
            parts = ((cands[0].get("content") or {}).get("parts") or []) if cands else []
            txt = " ".join((p.get("text") or "").strip() for p in parts).strip()
            return (txt, f"gemini-audio:{model}") if txt else ("", "gemini-audio-vacio")
        return "", f"gemini-audio-http-{resp.status_code}"
    except Exception as exc:
        return "", f"gemini-audio-err:{_sanitize_error(exc)[:60]}"

def _download_and_transcribe_audio(url: str) -> dict[str, Any]:
    import os, tempfile, uuid
    tmpdir = tempfile.gettempdir()
    base = os.path.join(tmpdir, f"wr_{uuid.uuid4().hex}")
    raw_tpl = f"{base}.%(ext)s"
    mp3_path = f"{base}.mp3"
    out = {"ok": False, "transcripcion": "", "motor": "ninguno", "error": ""}
    relay_url = os.getenv("AUDIO_FETCHER_URL", "").strip().rstrip("/")
    relay_token = os.getenv("AUDIO_FETCHER_TOKEN", "").strip()
    if relay_url and not relay_url.startswith("https://TU_RELAY_REAL"):
        try:
            headers = {"X-Relay-Token": relay_token} if relay_token else {}
            with httpx.Client(timeout=105.0) as client:
                r = client.post(f"{relay_url}/extract-audio", json={"url": url}, headers=headers)
            if r.status_code != 200:
                out["error"] = f"Relay HTTP {r.status_code}: {r.text[:140]}"
                return out
            payload = r.json()
            b64_audio = (payload.get("audio_mp3_b64") or "").strip()
            if not payload.get("ok") or not b64_audio:
                out["error"] = "Relay sin audio_mp3_b64"
                return out
            import base64
            with open(mp3_path, "wb") as f:
                f.write(base64.b64decode(b64_audio))
            txt, motor = _transcribe_with_groq(mp3_path)
            if not txt:
                txt, motor = _transcribe_with_gemini_audio(mp3_path)
            if not txt:
                out["error"] = f"Audio de relay sin transcripción ({motor})"
                return out
            out["ok"] = True
            out["transcripcion"] = txt
            out["motor"] = motor
            return out
        except Exception as exc:
            out["error"] = f"Error relay: {_sanitize_error(exc)[:140]}"
            return out

    try:
        base_cmd = [
            "yt-dlp",
            "--no-warnings",
            "--no-playlist",
            "-f", "bestaudio/best",
            "-o", raw_tpl,
            url,
        ]
        dl = subprocess.run(base_cmd, capture_output=True, text=True, timeout=60)
        matches = [
            os.path.join(tmpdir, fn)
            for fn in os.listdir(tmpdir)
            if fn.startswith(os.path.basename(base) + ".") and not fn.endswith(".part")
        ]
        if dl.returncode != 0 or not matches:
            cookie_flags = _cookie_args(url)
            if cookie_flags:
                try:
                    fb_cmd = [
                        "yt-dlp",
                        "--no-warnings",
                        "--no-playlist",
                        *cookie_flags,
                        "-f", "bestaudio/best",
                        "-o", raw_tpl,
                        url,
                    ]
                    dl = subprocess.run(fb_cmd, capture_output=True, text=True, timeout=60)
                    matches = [
                        os.path.join(tmpdir, fn)
                        for fn in os.listdir(tmpdir)
                        if fn.startswith(os.path.basename(base) + ".") and not fn.endswith(".part")
                    ]
                finally:
                    if "--cookies" in cookie_flags:
                        idx = cookie_flags.index("--cookies")
                        if idx + 1 < len(cookie_flags):
                            try:
                                os.remove(cookie_flags[idx + 1])
                            except OSError:
                                pass
        if dl.returncode != 0 or not matches:
            err_line = (dl.stderr or dl.stdout or "fallo descarga yt-dlp").strip().splitlines()[-1][:140]
            out["error"] = f"No se pudo descargar el audio ({err_line})"
            return out

        src_media = matches[0]
        ff = subprocess.run(
            ["ffmpeg", "-y", "-i", src_media, "-vn", "-ac", "1", "-ar", "16000", "-b:a", "32k", mp3_path],
            capture_output=True, text=True, timeout=45,
        )
        if ff.returncode != 0 or not os.path.isfile(mp3_path):
            out["error"] = "No se pudo convertir el audio a MP3 con ffmpeg"
            return out

        txt, motor = _transcribe_with_groq(mp3_path)
        if not txt:
            txt, motor = _transcribe_with_gemini_audio(mp3_path)
        if not txt:
            out["error"] = f"Audio descargado pero no se pudo transcribir ({motor})"
            return out

        out["ok"] = True
        out["transcripcion"] = txt
        out["motor"] = motor
        return out
    except subprocess.TimeoutExpired:
        out["error"] = "Timeout descargando o convirtiendo el audio"
        return out
    except Exception as exc:
        out["error"] = f"Error de audio: {_sanitize_error(exc)[:120]}"
        return out
    finally:
        import glob, time
        now = time.time()
        for cf in glob.glob("/tmp/warroom_ig_*.txt"):
            try:
                if now - os.path.getmtime(cf) > 300:
                    os.remove(cf)
            except OSError:
                pass
        for fn in os.listdir(tmpdir):
            if fn.startswith(os.path.basename(base)):
                try:
                    os.remove(os.path.join(tmpdir, fn))
                except OSError:
                    pass

def _extract_video_metadata(url: str) -> Dict[str, Any]:
    meta: Dict[str, Any] = {
        "titulo": "",
        "duracion_seg": 0,
        "vistas_publicas": 0,
        "likes_publicos": 0,
        "comentarios_publicos": 0,
        "uploader": "",
        "extraccion_nota": "metadatos-web",
    }

    cmd = [
        "yt-dlp",
        "--no-warnings",
        "--no-playlist",
        *_cookie_args(url),
        "--skip-download",
        "--print",
        "%(title)s\t%(duration)s\t%(view_count)s\t%(like_count)s\t%(comment_count)s\t%(uploader)s",
        url,
    ]
    try:
        proc = subprocess.run(cmd, capture_output=True, text=True, timeout=25)
        if proc.returncode == 0 and proc.stdout.strip():
            last_line = proc.stdout.strip().splitlines()[-1]
            parts = last_line.split("\t")
            if len(parts) >= 6:
                meta["titulo"] = parts[0].strip()
                meta["duracion_seg"] = _parse_int(parts[1])
                meta["vistas_publicas"] = _parse_int(parts[2])
                meta["likes_publicos"] = _parse_int(parts[3])
                meta["comentarios_publicos"] = _parse_int(parts[4])
                meta["uploader"] = parts[5].strip()
                meta["extraccion_nota"] = "yt-dlp"
    except FileNotFoundError:
        meta["extraccion_nota"] = "sin-yt-dlp"
    except Exception as exc:
        meta["extraccion_nota"] = f"yt-dlp-parcial:{_sanitize_error(exc)[:60]}"

    if not meta["titulo"]:
        try:
            with httpx.Client(timeout=10.0, follow_redirects=True, headers={"User-Agent": "Mozilla/5.0"}) as client:
                resp = client.get(url)
                if resp.status_code == 200:
                    m = re.search(r"<title[^>]*>(.*?)</title>", resp.text, re.IGNORECASE | re.DOTALL)
                    if m:
                        meta["titulo"] = re.sub(r"\s+", " ", m.group(1)).strip()[:180]
        except Exception:
            pass

    return meta


def _ytsearch_batch(search_expr: str, limit: int = 4) -> List[Dict[str, Any]]:
    items: List[Dict[str, Any]] = []
    cmd = [
        "yt-dlp",
        "--no-warnings",
        "--flat-playlist",
        "--print",
        "%(id)s\t%(title)s\t%(view_count)s\t%(duration)s\t%(uploader)s",
        f"ytsearch{limit}:{search_expr}",
    ]
    try:
        proc = subprocess.run(cmd, capture_output=True, text=True, timeout=12)
        if proc.returncode == 0 and proc.stdout.strip():
            for line in proc.stdout.strip().splitlines():
                parts = line.split("\t")
                if len(parts) >= 5 and parts[0].strip():
                    vid_id = parts[0].strip()
                    items.append(
                        {
                            "plataforma": "YouTube Shorts",
                            "url": f"https://www.youtube.com/shorts/{vid_id}",
                            "titulo": parts[1].strip(),
                            "vistas": _parse_int(parts[2]),
                            "duracion_seg": _parse_int(parts[3]),
                            "creador": parts[4].strip(),
                            "consulta": search_expr,
                        }
                    )
    except Exception:
        pass
    return items


def _extraer_keywords(query: str) -> List[str]:
    stop = {
        "de", "del", "la", "las", "el", "los", "y", "e", "o", "u",
        "en", "por", "para", "con", "sin", "un", "una", "unos", "unas",
        "caba", "buenos", "aires", "argentina", "comuna", "barrio", "shorts",
    }
    tokens = re.findall(r"[a-zA-ZáéíóúÁÉÍÓÚñÑ0-9]+", query.lower())
    kws: List[str] = []
    for t in tokens:
        if len(t) >= 4 and t not in stop and t not in kws:
            kws.append(t)
    return kws[:3]


def _search_viral_shorts(query: str, limit: int = 6) -> List[Dict[str, Any]]:
    kws = _extraer_keywords(query)
    candidatos: List[str] = []
    for kw in kws[:2]:
        candidatos.append(f"{kw} CABA shorts")
        candidatos.append(f"{kw} Buenos Aires shorts")
    if kws:
        candidatos.append(f"{kws[0]} Argentina")

    vistos_url = set()
    acumulados: List[Dict[str, Any]] = []

    for expr in candidatos:
        if len(acumulados) >= limit:
            break
        for item in _ytsearch_batch(expr, limit=4):
            u = item["url"]
            if u not in vistos_url:
                vistos_url.add(u)
                acumulados.append(item)
                if len(acumulados) >= limit:
                    break

    acumulados.sort(key=lambda x: x.get("vistas", 0), reverse=True)
    return acumulados[:limit]

class SnapshotManualIn(BaseModel):
    url: str
    metrica_id: Optional[int] = None
    fuente: str = "manual"
    vistas: Optional[int] = None
    alcance: Optional[int] = None
    me_gusta: Optional[int] = None
    comentarios: Optional[int] = None
    compartidos: Optional[int] = None
    guardados: Optional[int] = None
    duracion_seg: Optional[int] = None
    confianza: str = "alta"


def _url_hash(url: str) -> str:
    return hashlib.sha256(url.strip().encode("utf-8")).hexdigest()[:16]


def _metric_item(value: Optional[int], source: str) -> Dict[str, Any]:
    available = value is not None and value >= 0
    return {
        "valor": value if available else None,
        "origen": source if available else "no_disponible",
        "disponible": available,
    }


def _compute_traction_from_history(
    url_hash: str,
    likes: Optional[int],
    comments: Optional[int],
    views: Optional[int],
    shares: Optional[int],
) -> Dict[str, Any]:
    ratio_cl = round(comments / likes, 4) if (comments is not None and likes and likes > 0) else None
    interactions_total = sum(v for v in (likes, comments, shares) if v is not None and v >= 0)
    engagement_real_pct = (
        round((interactions_total / views) * 100.0, 2)
        if (views is not None and views > 0)
        else None
    )

    delta_likes = None
    delta_comments = None
    velocidad_hora = None

    with get_conn() as conn:
        row = conn.execute(
            """
            SELECT me_gusta, comentarios, captured_at
            FROM metricas_snapshots
            WHERE url_hash = %s
            ORDER BY captured_at DESC
            LIMIT 1
            """,
            (url_hash,),
        ).fetchone()

    if row:
        prev_likes, prev_comments, prev_ts = row
        if likes is not None and prev_likes is not None:
            delta_likes = likes - prev_likes
        if comments is not None and prev_comments is not None:
            delta_comments = comments - prev_comments
        if prev_ts is not None and delta_likes is not None:
            now_ts = datetime.now(timezone.utc)
            if prev_ts.tzinfo is None:
                prev_ts = prev_ts.replace(tzinfo=timezone.utc)
            hours = max((now_ts - prev_ts).total_seconds() / 3600.0, 0.25)
            velocidad_hora = round(delta_likes / hours, 2)

    return {
        "ratio_comentarios_likes": ratio_cl,
        "engagement_real_pct": engagement_real_pct,
        "delta_likes_prev": delta_likes,
        "delta_comments_prev": delta_comments,
        "velocidad_hora": velocidad_hora,
    }


def _save_metric_snapshot(
    url: str,
    fuente: str,
    vistas: Optional[int],
    me_gusta: Optional[int],
    comentarios: Optional[int],
    compartidos: Optional[int],
    guardados: Optional[int],
    alcance: Optional[int],
    duracion_seg: Optional[int],
    confianza: str,
    metrica_id: Optional[int] = None,
) -> int:
    uh = _url_hash(url)
    with get_conn() as conn:
        row = conn.execute(
            """
            INSERT INTO metricas_snapshots (
                metrica_id, url, url_hash, fuente, vistas, me_gusta,
                comentarios, compartidos, guardados, alcance, duracion_seg, confianza
            )
            VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s)
            RETURNING id
            """,
            (
                metrica_id, url.strip(), uh, fuente, vistas, me_gusta,
                comentarios, compartidos, guardados, alcance, duracion_seg, confianza,
            ),
        ).fetchone()
    return int(row[0])


def _clean_spanish_copy(text: str, has_duration: bool = True) -> str:
    replacements = {
        "Dejámeme": "Dejame",
        "vamos naturalizar": "vamos a naturalizar",
        "dejamelo": "dejámelo",
        "que ya no sorpresa": "que ya no sorprenden",
        "ya no sorpresa": "ya no sorprenden",
        "DATos": "DATOS",
        "no anda": "no funciona",
    }
    out = text
    for bad, good in replacements.items():
        out = out.replace(bad, good)
    out = re.sub(r"\bque ya no sorpres[a-z]*\b", "que ya no sorprenden", out, flags=re.IGNORECASE)
    if not has_duration:
        out = re.sub(r"\(\s*\d+\s*[-–]\s*\d+\s*s(?:eg)?\s*\)", "(sin marca de tiempo)", out, flags=re.IGNORECASE)
        out = re.sub(r"\b\d{1,2}:\d{2}\b", "N/D", out)
    return out


class UrlAnalisisRequest(BaseModel):
    url: str
    comuna: Optional[str] = "Comuna 14"
    barrio: Optional[str] = "Palermo"
    evento: Optional[str] = ""
    tematica: Optional[str] = "Movilidad Urbana"
    vistas_manuales: Optional[int] = None
    retencion_manual_pct: Optional[float] = None
    compartidos_manuales: Optional[int] = None
    interacciones_manuales: Optional[int] = None
    me_gusta_manuales: Optional[int] = None
    comentarios_manuales: Optional[int] = None
    guardados_manuales: Optional[int] = None
    alcance_manual: Optional[int] = None
    tono: str = "cronico"
    contexto: Optional[str] = None


@app.post("/api/analizar-url")
async def analizar_url(req: UrlAnalisisRequest):
    url = req.url.strip()
    if not (url.startswith("http://") or url.startswith("https://")):
        raise HTTPException(status_code=400, detail="Ingresá una URL válida con http:// o https://")

    data = _extract_video_metadata(url)
    audio_res = _download_and_transcribe_audio(url)
    transcripcion = (audio_res.get("transcripcion") or "").strip()
    if not (audio_res.get("ok") or audio_res.get("transcripcion_ok")) or not transcripcion:
        raise HTTPException(
            status_code=422,
            detail={
                "error": "No se pudo obtener transcripción real del enlace",
                "motivo": audio_res.get("error") or "bloqueo-antibot-o-sin-audio",
                "fuente": data.get("extraccion_nota", "metadatos-web"),
            },
        )

    src_note = data.get("extraccion_nota", "scraper")
    vistas = req.vistas_manuales if req.vistas_manuales is not None else (data.get("vistas_publicas") or None)
    vistas_src = "manual" if req.vistas_manuales is not None else src_note

    likes = req.me_gusta_manuales if req.me_gusta_manuales is not None else (data.get("likes_publicos") or None)
    likes_src = "manual" if req.me_gusta_manuales is not None else src_note

    comments = req.comentarios_manuales if req.comentarios_manuales is not None else (data.get("comentarios_publicos") or None)
    comments_src = "manual" if req.comentarios_manuales is not None else src_note

    shares = req.compartidos_manuales
    shares_src = "manual" if req.compartidos_manuales is not None else "no_disponible"

    saves = req.guardados_manuales
    saves_src = "manual" if req.guardados_manuales is not None else "no_disponible"

    reach = req.alcance_manual
    reach_src = "manual" if req.alcance_manual is not None else "no_disponible"

    dur = data.get("duracion_seg")
    dur_valid = dur if (isinstance(dur, (int, float)) and dur > 0) else None

    faltantes: List[str] = []
    if dur_valid is None:
        faltantes.append("duracion_seg")
    if vistas is None:
        faltantes.append("vistas")
    if shares is None:
        faltantes.append("compartidos")
    if saves is None:
        faltantes.append("guardados")
    if reach is None:
        faltantes.append("alcance")

    confianza = "alta" if len(faltantes) <= 1 else ("media" if len(faltantes) <= 3 else "baja")
    uh = _url_hash(url)
    traccion = _compute_traction_from_history(uh, likes, comments, vistas, shares)

    snapshot_id = _save_metric_snapshot(
        url=url,
        fuente=src_note,
        vistas=vistas,
        me_gusta=likes,
        comentarios=comments,
        compartidos=shares,
        guardados=saves,
        alcance=reach,
        duracion_seg=int(dur_valid) if dur_valid is not None else None,
        confianza=confianza,
    )

    interacciones = (
        req.interacciones_manuales
        if req.interacciones_manuales is not None
        else sum(v for v in (likes, comments, shares) if v is not None and v >= 0)
    )
    retencion = req.retencion_manual_pct or 0.0
    eng_pct = traccion["engagement_real_pct"] if traccion["engagement_real_pct"] is not None else 0.0
    vir_pct = 0.0

    barrio = req.barrio or "Palermo"
    comuna = req.comuna or _infer_comuna(barrio)
    evento = req.evento or ""
    tematica = req.tematica or "Movilidad Urbana"
    tono = (req.tono or "cronico").strip().lower()

    prompt = (
        "Actuá como analista de comunicación urbana en CABA. REGLA ESTRICTA ANTI-ALUCINACIONES:\n"
        "- NO inventes calles, líneas, tiempos de viaje, causas técnicas ni métricas que no estén en los datos provistos.\n"
        "- Separá SIEMPRE 'HECHOS VERIFICADOS' (solo transcripción/metadatos) de 'INFERENCIAS' (marcadas explícitamente).\n"
        "- Si duracion_seg es N/D, NO finjas cortes exactos de segundos.\n"
        f"- Registro/tono solicitado: {tono} (denuncia | cronico | explicativo | humor).\n"
        f"URL: {url}\n"
        f"Territorio: comuna={comuna}, barrio={barrio}, evento={evento or 'N/D'}, temática={tematica}\n"
        f"Metadatos: creador={data.get('uploader') or 'N/D'}, título={data.get('titulo') or 'N/D'}, duración={dur_valid or 'N/D'}\n"
        f"Métricas reales: vistas={vistas if vistas is not None else 'N/D'}, me_gusta={likes if likes is not None else 'N/D'}, "
        f"comentarios={comments if comments is not None else 'N/D'}, compartidos={shares if shares is not None else 'N/D'}, "
        f"guardados={saves if saves is not None else 'N/D'}, alcance={reach if reach is not None else 'N/D'}\n"
        f"Campos faltantes: {', '.join(faltantes) if faltantes else 'ninguno'}. Confianza: {confianza}.\n"
        f"Contexto usuario: {req.contexto or 'N/D'}.\n"
        f"Transcripción real ({audio_res.get('motor', 'N/D')}): {transcripcion}\n"
        "Entregá en español:\n"
        "1) HECHOS VERIFICADOS vs INFERENCIAS.\n"
        "2) Escala (1-10) con aclaración de degradación si faltan datos.\n"
        "3) Ajustes recomendados (sin inventar segundos si falta duración).\n"
        "4) Guion G-D-P-C, propuesta de Collab y 3 posts para X (español rioplatense limpio)."
    )

    texto_ia, err = await _call_gemini(prompt)
    analisis_limpio = _clean_spanish_copy(
        texto_ia or f"No se pudo obtener respuesta de Gemini ({err or 'sin detalle'}).",
        has_duration=dur_valid is not None,
    )

    metricas_detalle = {
        "vistas": _metric_item(vistas, vistas_src),
        "me_gusta": _metric_item(likes, likes_src),
        "comentarios": _metric_item(comments, comments_src),
        "compartidos": _metric_item(shares, shares_src),
        "guardados": _metric_item(saves, saves_src),
        "alcance": _metric_item(reach, reach_src),
    }

    return {
        "url": url,
        "url_hash": uh,
        "snapshot_id": snapshot_id,
        "comuna": comuna,
        "barrio": barrio,
        "evento": evento,
        "tono": tono,
        "metadatos": {
            "titulo": data.get("titulo"),
            "creador": data.get("uploader"),
            "duracion_seg": dur_valid,
            "vistas": vistas or 0,
            "interacciones": interacciones,
            "compartidos": shares or 0,
            "retencion_pct": retencion,
            "engagement_pct": eng_pct,
            "viralidad_pct": vir_pct,
            "fuente": src_note,
        },
        "metricas_detalle": metricas_detalle,
        "traccion": traccion,
        "evidencia": {
            "confianza": confianza,
            "faltantes": faltantes,
            "transcripcion_motor": audio_res.get("motor", "N/D"),
        },
        "analisis": analisis_limpio,
        "motor": f"gemini:{GEMINI_MODEL}" if texto_ia else "fallback",
    }


@app.get("/api/metricas/historico")
def obtener_historico_metricas(url: str = Query(..., min_length=5), limit: int = Query(50, ge=1, le=300)):
    uh = _url_hash(url)
    with get_conn() as conn:
        rows = conn.execute(
            """
            SELECT id, metrica_id, captured_at, fuente, vistas, me_gusta,
                   comentarios, compartidos, guardados, alcance, duracion_seg, confianza
            FROM metricas_snapshots
            WHERE url_hash = %s
            ORDER BY captured_at ASC
            LIMIT %s
            """,
            (uh, limit),
        ).fetchall()

    items = [
        {
            "id": r[0],
            "metrica_id": r[1],
            "captured_at": r[2].isoformat() if r[2] else None,
            "fuente": r[3],
            "vistas": r[4],
            "me_gusta": r[5],
            "comentarios": r[6],
            "compartidos": r[7],
            "guardados": r[8],
            "alcance": r[9],
            "duracion_seg": r[10],
            "confianza": r[11],
        }
        for r in rows
    ]
    return {"url": url.strip(), "url_hash": uh, "count": len(items), "snapshots": items}


@app.post("/api/metricas/snapshots/manual")
def cargar_snapshot_manual(item: SnapshotManualIn):
    url = item.url.strip()
    if not (url.startswith("http://") or url.startswith("https://")):
        raise HTTPException(status_code=400, detail="Ingresá una URL válida con http:// o https://")

    snap_id = _save_metric_snapshot(
        url=url,
        fuente=item.fuente or "manual",
        vistas=item.vistas,
        me_gusta=item.me_gusta,
        comentarios=item.comentarios,
        compartidos=item.compartidos,
        guardados=item.guardados,
        alcance=item.alcance,
        duracion_seg=item.duracion_seg,
        confianza=item.confianza or "alta",
        metrica_id=item.metrica_id,
    )
    uh = _url_hash(url)
    traccion = _compute_traction_from_history(uh, item.me_gusta, item.comentarios, item.vistas, item.compartidos)
    return {"ok": True, "snapshot_id": snap_id, "url_hash": uh, "traccion": traccion}


class SpeechPreRodajeRequest(BaseModel):
    tema: str
    comuna: str = "Comuna 14"
    barrio: str = "Palermo"
    formato: str = "Dato Corto"
    plataforma_objetivo: str = "TikTok + Instagram Reels + Shorts"
    links_referencia: Optional[List[str]] = None
    notas_speech: Optional[str] = None


@app.post("/api/generar-speech")
async def generar_speech_prerodaje(req: SpeechPreRodajeRequest):
    tema = req.tema.strip()
    if not tema:
        raise HTTPException(status_code=400, detail="Ingresá el tema o coyuntura para generar el speech.")

    barrio = req.barrio.strip() or "Palermo"
    comuna = _infer_comuna(barrio, req.comuna)
    query_busqueda = f"{tema} {barrio} Buenos Aires"
    referentes_buscados = _search_viral_shorts(query_busqueda, limit=6)

    referentes_links: List[Dict[str, Any]] = []
    for raw_url in (req.links_referencia or [])[:4]:
        u = raw_url.strip()
        if u.startswith("http://") or u.startswith("https://"):
            meta = _extract_video_metadata(u)
            referentes_links.append(
                {
                    "plataforma": "Link Referencia",
                    "url": u,
                    "titulo": meta["titulo"] or u,
                    "vistas": meta["vistas_publicas"],
                    "likes": meta["likes_publicos"],
                    "duracion_seg": meta["duracion_seg"],
                    "creador": meta["uploader"],
                }
            )

    todos_referentes = referentes_links + referentes_buscados
    resumen_refs = "\n".join(
        f"- [{r['plataforma']}] {r['titulo']} (vistas={r['vistas']}, dur={r['duracion_seg']}s, url={r['url']})"
        for r in todos_referentes[:8]
    ) or "Sin resultados automáticos externos; usar patrones probados de retención política urbana en CABA."

    prompt = (
        "Actuá como director creativo de video político corto y estratega de retención en CABA "
        "(TikTok, Instagram Reels y YouTube Shorts).\n"
        f"Objetivo pre-rodaje: tema='{tema}', comuna='{comuna}', barrio='{barrio}', "
        f"formato='{req.formato}', canales='{req.plataforma_objetivo}'.\n"
        f"Notas o ideas del vocero (Eduardo): {req.notas_speech or 'Ninguna'}.\n"
        f"Videos virales / referentes encontrados sobre temas afines:\n{resumen_refs}\n\n"
        "Generá un paquete listo para salir a grabar en la calle, en español:\n"
        "1) **Patrones virales detectados:** qué palabras clave, ángulos emocionales o estructuras están funcionando en este tema.\n"
        "2) **3 Opciones de Gancho (0 a 3 segundos):** frases exactas para decir a cámara + texto corto para poner en pantalla.\n"
        "3) **Speech Completo Cronometrado (35-45 segundos) bajo estructura G-D-P-C:**\n"
        "   - [0-3s] Gancho\n"
        "   - [3-18s] Desarrollo con dato concreto de CABA / barrio\n"
        "   - [18-32s] Propuesta concreta de gestión\n"
        "   - [32-42s] Cierre + llamado a comentar / Collab\n"
        "4) **Hilo de 3 tuits para X** derivado del mismo guion."
    )

    texto_ia, err = await _call_gemini(prompt)
    if not texto_ia:
        texto_ia = (
            f"(Fallback local: {err})\n\n"
            f"**Gancho 0-3s ({barrio} · {tema}):** 'En {barrio} pasa algo con {tema} que nadie te está mostrando con datos.'\n"
            f"**Desarrollo:** Mostrar el problema concreto en la cuadra y comparar cómo se gestiona hoy.\n"
            f"**Propuesta:** Medida puntual y medible para {comuna}.\n"
            f"**Cierre / Collab:** '¿Te pasa en tu cuadra? Etiquetá a quien tenga que verlo.'"
        )

    return {
        "tema": tema,
        "comuna": comuna,
        "barrio": barrio,
        "formato": req.formato,
        "referentes": todos_referentes[:8],
        "speech_optimizado": texto_ia,
        "motor": f"gemini:{GEMINI_MODEL}" if not err else "fallback",
    }
