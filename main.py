# -*- coding: utf-8 -*-
"""
Serviço PLJ — Gerador de Work Order (padrão PLJ, com fotos traduzidas em PT).

Fluxo:
  POST /gerar {"num": "4807"}  + header Authorization: Bearer <token do usuário Supabase>
    -> confere se o usuário é admin (tabela app_users no Supabase)
    -> acha a estimate no JobNimbus pelo número
    -> baixa o PDF do SumoQuote (attachment_id)
    -> pdfimages extrai as fotos (filtra as pequenas: logo/ícone)
    -> Claude lê o PDF + as fotos numeradas e devolve JSON estruturado em PT
    -> reportlab monta o PDF no padrão PLJ
    -> sobe no Storage do Supabase (bucket workorders) e devolve a URL pública
"""
import os
import io
import time
import json
import glob
import base64
import tempfile
import subprocess

import logging
import requests

logging.basicConfig(level=logging.INFO,
                    format="%(asctime)s %(levelname)s %(message)s")
log = logging.getLogger("plj")
from fastapi import FastAPI, Header, HTTPException
from fastapi.middleware.cors import CORSMiddleware
from pydantic import BaseModel
from PIL import Image as PILImage

from reportlab.lib.pagesizes import letter
from reportlab.lib.units import inch
from reportlab.lib import colors
from reportlab.lib.styles import ParagraphStyle
from reportlab.lib.enums import TA_CENTER
from reportlab.platypus import (SimpleDocTemplate, Paragraph, Spacer, Image,
                                Table, TableStyle, KeepTogether, HRFlowable,
                                PageBreak)

# ---------------------------------------------------------------- config
JOBNIMBUS_KEY = os.environ.get("JOBNIMBUS_KEY", "")
ANTHROPIC_KEY = os.environ.get("ANTHROPIC_KEY", "")
SUPABASE_URL = os.environ.get("SUPABASE_URL", "").rstrip("/")
SUPABASE_SERVICE_KEY = os.environ.get("SUPABASE_SERVICE_ROLE_KEY", "")
SUPABASE_ANON_KEY = os.environ.get("SUPABASE_ANON_KEY", "")
BUCKET = os.environ.get("WO_BUCKET", "workorders")
MODEL = os.environ.get("ANTHROPIC_MODEL", "claude-sonnet-4-6")

JN_BASE = "https://app.jobnimbus.com/api1"
MAX_FOTOS = 24          # teto de fotos mandadas pro Claude
FOTO_MAX_PX = 1400      # redimensiona antes de mandar pra API

app = FastAPI(title="PLJ Work Order generator")
from fastapi.middleware.gzip import GZipMiddleware
app.add_middleware(GZipMiddleware, minimum_size=2000)   # /qb/abertas: ~380 KB vira ~40 KB no celular
app.add_middleware(CORSMiddleware, allow_origins=["*"],
                   allow_methods=["*"], allow_headers=["*"])


class Req(BaseModel):
    num: str


# ---------------------------------------------------------------- estilos
YEL = colors.HexColor("#F2C200")
DARK = colors.HexColor("#1F1F1F")
GREY = colors.HexColor("#555555")

S_TITULO = ParagraphStyle("titulo", fontName="Helvetica-Bold", fontSize=16,
                          leading=19, textColor=DARK, alignment=TA_CENTER,
                          spaceAfter=2)
S_SUB = ParagraphStyle("sub", fontName="Helvetica", fontSize=9.5, leading=12,
                       textColor=GREY, alignment=TA_CENTER, spaceAfter=6)
S_SECAO = ParagraphStyle("secao", fontName="Helvetica-Bold", fontSize=12,
                         leading=15, textColor=DARK, spaceBefore=10,
                         spaceAfter=4)
S_NOTA = ParagraphStyle("nota", fontName="Helvetica-Oblique", fontSize=9.5,
                        leading=12.5, textColor=GREY, spaceAfter=6)
S_ETAPA = ParagraphStyle("etapa", fontName="Helvetica", fontSize=10,
                         leading=13.5, spaceAfter=5)
S_BULLET = ParagraphStyle("bullet", fontName="Helvetica", fontSize=10,
                          leading=13.5, leftIndent=12, bulletIndent=2,
                          spaceAfter=3)
S_FOTOT = ParagraphStyle("fotot", fontName="Helvetica-Bold", fontSize=10.5,
                         leading=13, textColor=DARK, spaceBefore=6,
                         spaceAfter=2)
S_FOTOD = ParagraphStyle("fotod", fontName="Helvetica", fontSize=9.5,
                         leading=12.5, spaceAfter=10)
S_CELL = ParagraphStyle("cell", fontName="Helvetica", fontSize=9.5, leading=12)
S_CELLB = ParagraphStyle("cellb", fontName="Helvetica-Bold", fontSize=9.5,
                         leading=12)


def _esc(t):
    return (str(t or "").replace("&", "&amp;")
            .replace("<", "&lt;").replace(">", "&gt;"))


# ---------------------------------------------------------------- jobnimbus
def jn_headers():
    return {"Authorization": "Bearer " + JOBNIMBUS_KEY,
            "Accept": "application/json"}


def find_estimate(num):
    flt = json.dumps({"must": [{"term": {"number": str(num)}}]})
    r = requests.get(f"{JN_BASE}/estimates", headers=jn_headers(),
                     params={"filter": flt}, timeout=60)
    if not r.ok:
        raise HTTPException(502, f"JobNimbus falhou ({r.status_code}).")
    results = (r.json() or {}).get("results") or []
    if not results:
        raise HTTPException(404, f"Estimate {num} não encontrada no JobNimbus.")
    return results[0]


def jn_contato(est):
    """Busca o contato ligado à estimate — é onde mora o endereço bom."""
    c = next((r for r in (est.get("related") or [])
              if r.get("type") == "contact"), None)
    if not c or not c.get("id"):
        return {}
    try:
        r = requests.get(f"{JN_BASE}/contacts/{c['id']}",
                         headers=jn_headers(), timeout=60)
        return r.json() if r.ok else {}
    except Exception:
        return {}


def dados_cliente(est):
    """Nome e endereço em partes, com a estimate como reserva."""
    ct = jn_contato(est)
    rel = next((r for r in (est.get("related") or [])
                if r.get("type") == "contact"), None)
    nome = (ct.get("display_name") or ct.get("name")
            or (rel or {}).get("name") or "").strip()
    def pega(k):
        return str(ct.get(k) or est.get(k) or "").strip()
    rua = " ".join(x for x in [pega("address_line1"),
                               pega("address_line2")] if x).strip()
    cid = pega("city")
    est_uf = pega("state_text")
    cep = pega("zip")
    completo = ", ".join(x for x in
                         [rua, cid, " ".join(y for y in [est_uf, cep] if y)]
                         if x)
    return {"cliente": nome, "rua": rua, "cidade": cid,
            "estado": est_uf, "cep": cep, "endereco": completo}


def jn_link(est):
    """Monta o endereço da estimate no site do JobNimbus.

    O site localiza a estimate pelo jnid; o trecho do job é ignorado,
    então serve qualquer id relacionado (usamos o do job quando existe).
    """
    est_id = str(est.get("jnid") or est.get("guid") or "").strip().lower()
    if not est_id:
        return ""
    rel = est.get("related") or []
    job = next((r for r in rel if r.get("type") == "job"), None)
    jobid = str((job or {}).get("id") or "").strip()
    if not jobid:
        jobid = str((rel[0] if rel else {}).get("id") or "").strip() or "0"
    return ("https://app.jobnimbus.com/job/" + jobid +
            "/estimates/" + est_id + "/view")


def download_pdf(attachment_id):
    r = requests.get(f"{JN_BASE}/files/{attachment_id}",
                     headers=jn_headers(), timeout=180)
    if not r.ok or not r.content[:4] == b"%PDF":
        raise HTTPException(502, "Não consegui baixar o PDF da estimate.")
    return r.content


# ---------------------------------------------------------------- claude
PROMPT = """Você escreve a ORDEM DE SERVIÇO da PLJ Carpentry (Cape Cod, MA) para a
equipe de campo ler no celular, em pé no canteiro. Recebe o PDF de uma estimate do
SumoQuote (em inglês) e as fotos extraídas dele, numeradas.

COMO ESCREVER — isto é o mais importante:
- PORTUGUÊS SIMPLES, do dia a dia da obra. Nada de linguagem formal ou técnica.
- Frases CURTAS: no máximo 12 palavras. Uma ação por frase.
- Verbo direto: "Trocar", "Instalar", "Tirar", "Vedar". Nunca "proceder à instalação",
  "efetuar a remoção", "realizar a substituição".
- Palavra simples sempre que der: "tirar" e não "remover"; "colocar" e não "posicionar";
  "medir" e não "aferir".
- CORTE O ÓBVIO. Não escreva o que qualquer carpinteiro já sabe (medir antes de cortar,
  usar EPI, limpar no fim, trabalhar com cuidado, proteger o piso). Só entra o que é
  específico DESTE job.
- Sem enrolação, sem introdução, sem repetir a mesma informação em dois lugares.
- Se uma etapa não muda nada na prática, não escreva ela.
- Nunca inclua preços, valores ou totais.

REGRAS DE CONTEÚDO:
- Escreva tudo em português (só nomes próprios, marcas e códigos ficam como estão).
- Nas fotos, DIGA A COR DA MARCAÇÃO quando existir ("o que está marcado em vermelho").
- Título da etapa: 1 a 3 palavras (o local ou a peça). Ex.: "PORTA DA FRENTE".
- Descrição da etapa: 1 frase curta.
- Descrição da foto: 1 frase curta dizendo o que fazer ali.
- "atencao": no MÁXIMO 4 itens, só o que causa retrabalho, erro caro ou atraso
  (divergência de marca/medida, esperar permit, material que ainda não chegou).
  Se não tiver nada de verdade, devolva lista vazia.

O CABEÇALHO — só estes campos, nada mais:
- "endereco": endereço do imóvel, copiado do PDF. Se não achar, devolva "".
- "vendedor": nome do vendedor/sales rep, copiado do PDF. Se não achar, devolva "".
- "servicos": lista curta com os TIPOS de serviço, 2 a 5 palavras cada.
  Ex.: ["Troca de 6 janelas", "Trim de PVC"]. Só o tipo, sem detalhe nem medida.
- NÃO INVENTE NADA. Se a informação não está no PDF, devolva "" ou lista vazia.
  Não deduza, não estime, não complete com o que "provavelmente" é.
- NÃO coloque no cabeçalho: forma de pagamento, valores, datas, número do contrato,
  especificação técnica completa, nem repetir o nome do cliente.
- DESCARTE (manter=false) fotos que sejam logo, capa, certificado de seguro,
  certificação de fabricante, tabela de preços, assinatura ou página só de texto.
  Fique só com fotos reais do imóvel.

EXEMPLOS DO TOM CERTO:
  RUIM: "Proceder à remoção do trim de madeira existente ao redor do vão da porta
         frontal e efetuar a instalação de novo trim em PVC."
  BOM:  "Tirar o trim de madeira da porta e colocar trim de PVC."
  RUIM: "Verificar cuidadosamente as medidas antes de realizar os cortes."
  BOM:  (não escrever — é óbvio)

Responda SOMENTE com um objeto JSON válido, sem markdown, sem crases, no formato:
{
  "titulo": "TRIM E JANELAS",
  "endereco": "19 Janet Street, Plymouth, MA 02360",
  "vendedor": "Rob Silva",
  "servicos": ["Troca de 6 janelas", "Trim de PVC"],
  "partes": [
    {"titulo": "PARTE A — TRIM DE PVC",
     "nota": "Trocar só o que está marcado em vermelho.",
     "etapas": [{"titulo": "PORTA DA FRENTE",
                 "descricao": "Tirar o trim de madeira e colocar trim de PVC."}]}
  ],
  "atencao": ["Não começar antes do permit sair."],
  "fotos": [{"foto": 1, "manter": true, "titulo": "Frente da casa",
             "descricao": "Trocar as 2 janelas marcadas em amarelo."}]
}
O campo "foto" é o número da foto conforme enviada. Inclua TODAS as fotos na lista,
com manter=true ou manter=false."""


def _img_block(path):
    im = PILImage.open(path).convert("RGB")
    if max(im.size) > FOTO_MAX_PX:
        r = FOTO_MAX_PX / float(max(im.size))
        im = im.resize((int(im.size[0] * r), int(im.size[1] * r)))
    buf = io.BytesIO()
    im.save(buf, format="JPEG", quality=82)
    return {"type": "image",
            "source": {"type": "base64", "media_type": "image/jpeg",
                       "data": base64.b64encode(buf.getvalue()).decode()}}


def claude_analyze(pdf_bytes, photos, cliente, endereco, total):
    content = [{
        "type": "document",
        "source": {"type": "base64", "media_type": "application/pdf",
                   "data": base64.b64encode(pdf_bytes).decode()}
    }]
    for i, p in enumerate(photos[:MAX_FOTOS], 1):
        content.append({"type": "text", "text": f"FOTO {i}:"})
        content.append(_img_block(p))
    content.append({"type": "text", "text":
                    f"Cliente: {cliente}\nEndereço: {endereco}\n\n{PROMPT}"})

    r = requests.post(
        "https://api.anthropic.com/v1/messages",
        headers={"x-api-key": ANTHROPIC_KEY,
                 "anthropic-version": "2023-06-01",
                 "content-type": "application/json"},
        json={"model": MODEL, "max_tokens": 8000,
              "messages": [{"role": "user", "content": content}]},
        timeout=600)
    if not r.ok:
        raise HTTPException(502, f"Claude falhou ({r.status_code}): {r.text[:300]}")
    txt = "".join(b.get("text", "") for b in r.json().get("content", [])).strip()
    if txt.startswith("```"):
        txt = txt.split("```")[1]
        if txt.startswith("json"):
            txt = txt[4:]
    a = txt.find("{")
    b = txt.rfind("}")
    if a == -1 or b == -1:
        raise HTTPException(502, "Claude não devolveu JSON.")
    return json.loads(txt[a:b + 1])


# ---------------------------------------------------------------- pdf
def _linha_amarela():
    return HRFlowable(width="100%", thickness=2.2, color=YEL,
                      spaceBefore=3, spaceAfter=8)


def build_pdf(out_path, wo, cliente, endereco, vendedor, servicos, photos):
    doc = SimpleDocTemplate(out_path, pagesize=letter,
                            leftMargin=0.8 * inch, rightMargin=0.8 * inch,
                            topMargin=0.7 * inch, bottomMargin=0.7 * inch,
                            title="Ordem de Serviço — PLJ Carpentry")
    F = []
    titulo = _esc(wo.get("titulo", "")).upper()
    F.append(Paragraph(f"ORDEM DE SERVIÇO — {titulo}", S_TITULO))
    F.append(Paragraph("PLJ CARPENTRY &amp; REMODELING", S_SUB))
    F.append(_linha_amarela())

    if isinstance(servicos, (list, tuple)):
        servicos = " · ".join(str(s) for s in servicos if s)
    linhas = [["CLIENTE", cliente], ["ENDEREÇO", endereco],
              ["VENDEDOR", vendedor], ["SERVIÇOS", servicos]]
    linhas = [[k, v] for k, v in linhas if str(v or "").strip()]
    dados = [[Paragraph(_esc(k), S_CELLB), Paragraph(_esc(v), S_CELL)]
             for k, v in linhas]
    t = Table(dados, colWidths=[1.35 * inch, 5.55 * inch])
    t.setStyle(TableStyle([
        ("GRID", (0, 0), (-1, -1), 0.6, colors.HexColor("#CCCCCC")),
        ("BACKGROUND", (0, 0), (0, -1), colors.HexColor("#F5F5F5")),
        ("VALIGN", (0, 0), (-1, -1), "TOP"),
        ("TOPPADDING", (0, 0), (-1, -1), 5),
        ("BOTTOMPADDING", (0, 0), (-1, -1), 5),
        ("LEFTPADDING", (0, 0), (-1, -1), 6),
    ]))
    F.append(t)
    F.append(Spacer(1, 10))

    for parte in (wo.get("partes") or []):
        F.append(Paragraph(_esc(parte.get("titulo", "")).upper(), S_SECAO))
        if parte.get("nota"):
            F.append(Paragraph(_esc(parte["nota"]), S_NOTA))
        for i, et in enumerate(parte.get("etapas") or [], 1):
            tit = _esc(et.get("titulo", ""))
            des = _esc(et.get("descricao", ""))
            F.append(Paragraph(f"<b>{i}. {tit}</b> — {des}", S_ETAPA))

    if wo.get("atencao"):
        F.append(Paragraph("ATENÇÃO", S_SECAO))
        for b in wo["atencao"]:
            F.append(Paragraph(_esc(b), S_BULLET, bulletText="•"))

    if photos:
        F.append(PageBreak())
        F.append(Paragraph("FOTOS DO LOCAL", S_SECAO))
        F.append(_linha_amarela())
        for path, tit, des in photos:
            try:
                iw, ih = PILImage.open(path).size
            except Exception:
                continue
            w = 4.9 * inch
            h = w * (ih / float(iw))
            if h > 5.4 * inch:
                h = 5.4 * inch
                w = h * (iw / float(ih))
            bloco = [Image(path, width=w, height=h)]
            if tit:
                bloco.append(Paragraph(_esc(tit), S_FOTOT))
            if des:
                bloco.append(Paragraph(_esc(des), S_FOTOD))
            F.append(KeepTogether(bloco))

    doc.build(F)
    return out_path


# ---------------------------------------------------------------- supabase
def quem_e(authorization):
    """Devolve (email, papel) de quem está chamando."""
    if not authorization:
        raise HTTPException(401, "Sem token.")
    tok = authorization.replace("Bearer ", "").strip()
    u = requests.get(f"{SUPABASE_URL}/auth/v1/user",
                     headers={"Authorization": "Bearer " + tok,
                              "apikey": SUPABASE_ANON_KEY}, timeout=30)
    if not u.ok:
        raise HTTPException(401, "Token inválido.")
    email = (u.json() or {}).get("email")
    q = requests.get(f"{SUPABASE_URL}/rest/v1/app_users",
                     params={"email": f"eq.{email}", "select": "role,name"},
                     headers={"Authorization": "Bearer " + SUPABASE_SERVICE_KEY,
                              "apikey": SUPABASE_SERVICE_KEY}, timeout=30)
    linhas = q.json() if q.ok else []
    if not linhas:
        raise HTTPException(403, "Usuário sem permissão.")
    return email, (linhas[0].get("role") or ""), (linhas[0].get("name") or "")


def check_admin(authorization):
    if not authorization:
        raise HTTPException(401, "Sem token.")
    tok = authorization.replace("Bearer ", "").strip()
    u = requests.get(f"{SUPABASE_URL}/auth/v1/user",
                     headers={"Authorization": "Bearer " + tok,
                              "apikey": SUPABASE_ANON_KEY}, timeout=30)
    if not u.ok:
        raise HTTPException(401, "Token inválido.")
    email = (u.json() or {}).get("email")
    q = requests.get(f"{SUPABASE_URL}/rest/v1/app_users",
                     params={"email": f"eq.{email}", "select": "role"},
                     headers={"Authorization": "Bearer " + SUPABASE_SERVICE_KEY,
                              "apikey": SUPABASE_SERVICE_KEY}, timeout=30)
    rows = q.json() if q.ok else []
    if not rows or rows[0].get("role") != "admin":
        raise HTTPException(403, "Só admin pode gerar Work Order.")
    return email


def upload_pdf(local_path, num):
    nome = f"WO_{num}_{os.urandom(3).hex()}.pdf"
    with open(local_path, "rb") as f:
        r = requests.post(
            f"{SUPABASE_URL}/storage/v1/object/{BUCKET}/{nome}",
            headers={"Authorization": "Bearer " + SUPABASE_SERVICE_KEY,
                     "apikey": SUPABASE_SERVICE_KEY,
                     "Content-Type": "application/pdf",
                     "x-upsert": "true"},
            data=f.read(), timeout=180)
    if not r.ok:
        raise HTTPException(502, f"Falha ao subir no Storage: {r.text[:200]}")
    return f"{SUPABASE_URL}/storage/v1/object/public/{BUCKET}/{nome}"


def extrair_fotos(pdf_path, tmpdir):
    subprocess.run(["pdfimages", "-all", "-p", pdf_path,
                    os.path.join(tmpdir, "img")], check=False)
    out = []
    for p in sorted(glob.glob(os.path.join(tmpdir, "img*"))):
        try:
            w, h = PILImage.open(p).size
            if w >= 200 and h >= 150:
                if not p.lower().endswith(".png"):
                    np_ = p + ".png"
                    PILImage.open(p).convert("RGB").save(np_)
                    p = np_
                out.append(p)
        except Exception:
            pass
    return out


# ---------------------------------------------------------------- rotas
@app.get("/")
def health():
    return {"ok": True, "service": "PLJ Work Order generator"}


@app.post("/link")
def link(req: Req, authorization: str = Header(default="")):
    """Só devolve o endereço da estimate no JobNimbus. Rápido, sem gerar PDF."""
    check_admin(authorization)
    est = find_estimate(req.num)
    d = dados_cliente(est)
    return {"ok": True, "num": req.num, "jn_url": jn_link(est),
            "cliente": d["cliente"], "rua": d["rua"], "cidade": d["cidade"],
            "estado": d["estado"], "cep": d["cep"], "endereco": d["endereco"],
            "total": est.get("total"), "vendedor": est.get("sales_rep_name", "")}


@app.post("/gerar")
def gerar(req: Req, authorization: str = Header(default="")):
    check_admin(authorization)
    est = find_estimate(req.num)
    att = est.get("attachment_id")
    if not att:
        raise HTTPException(404, "Estimate sem PDF anexo.")

    d = dados_cliente(est)
    cliente = d["cliente"]
    endereco = d["endereco"]
    vendedor = str(est.get("sales_rep_name", "") or "").strip()
    pdf_bytes = download_pdf(att)

    with tempfile.TemporaryDirectory() as tmp:
        src = os.path.join(tmp, "src.pdf")
        with open(src, "wb") as f:
            f.write(pdf_bytes)

        fotos = extrair_fotos(src, tmp)
        analise = claude_analyze(pdf_bytes, fotos, cliente, endereco,
                                 est.get("total"))

        info = {int(f.get("foto", 0)): f for f in (analise.get("fotos") or [])}
        wo_photos = []
        for i, p in enumerate(fotos[:MAX_FOTOS], 1):
            dfoto = info.get(i)
            if dfoto and dfoto.get("manter"):
                wo_photos.append((p, dfoto.get("titulo", ""),
                                  dfoto.get("descricao", "")))

        out = os.path.join(tmp, "out.pdf")
        end_final = endereco or str(analise.get("endereco", "") or "").strip()
        vend_final = vendedor or str(analise.get("vendedor", "") or "").strip()
        build_pdf(out, analise, cliente, end_final, vend_final,
                  analise.get("servicos") or "", wo_photos)
        url = upload_pdf(out, req.num)

    return {"ok": True, "cliente": cliente, "url": url,
            "jn_url": jn_link(est),
            "titulo": analise.get("titulo", ""),
            "fotos_incluidas": len(wo_photos),
            "fotos_extraidas": len(fotos)}


# =====================================================================
# QUICKBOOKS — OAuth, tokens e financeiro por projeto
# =====================================================================
import re as _re
import secrets as _secrets
from datetime import date as _date
from fastapi.responses import RedirectResponse, HTMLResponse

QB_ID = os.environ.get("QB_CLIENT_ID", "")
QB_SECRET = os.environ.get("QB_CLIENT_SECRET", "")
SERVICE_URL = os.environ.get("SERVICE_URL", "").rstrip("/")
QB_REDIRECT = SERVICE_URL + "/qb/callback"
QB_DISCOVERY = "https://developer.api.intuit.com/.well-known/openid_configuration"
QB_AUTH_PADRAO = "https://appcenter.intuit.com/connect/oauth2"
QB_TOKEN_PADRAO = "https://oauth.platform.intuit.com/oauth2/v1/tokens/bearer"
QB_API = "https://quickbooks.api.intuit.com/v3/company"
QB_MINOR = "75"
_qb_estado = {}
_qb_cache = {"access": None, "exp": 0, "realm": None}
_qb_endp = {"auth": None, "token": None, "quando": 0}


def qb_endpoints():
    """Pega os endereços no discovery document da Intuit (com reserva fixa)."""
    agora = time.time()
    if _qb_endp["auth"] and (agora - _qb_endp["quando"]) < 86400:
        return _qb_endp["auth"], _qb_endp["token"]
    a, t = QB_AUTH_PADRAO, QB_TOKEN_PADRAO
    try:
        r = requests.get(QB_DISCOVERY, timeout=20)
        if r.ok:
            j = r.json()
            a = j.get("authorization_endpoint") or a
            t = j.get("token_endpoint") or t
    except Exception:
        pass
    _qb_endp.update({"auth": a, "token": t, "quando": agora})
    return a, t


# ---------------------------------------------------------- tokens
def qb_sb_headers():
    return {"Authorization": "Bearer " + SUPABASE_SERVICE_KEY,
            "apikey": SUPABASE_SERVICE_KEY,
            "Content-Type": "application/json"}


def qb_ler():
    r = requests.get(f"{SUPABASE_URL}/rest/v1/qb_tokens",
                     params={"id": "eq.1", "select": "*"},
                     headers=qb_sb_headers(), timeout=30)
    linhas = r.json() if r.ok else []
    return linhas[0] if linhas else None


def qb_gravar(realm, refresh):
    r = requests.post(f"{SUPABASE_URL}/rest/v1/qb_tokens",
                      headers={**qb_sb_headers(),
                               "Prefer": "resolution=merge-duplicates"},
                      json={"id": 1, "realm_id": realm,
                            "refresh_token": refresh},
                      timeout=30)
    if not r.ok:
        log.error("Falha ao salvar o token do QuickBooks: %s %s",
                  r.status_code, (r.text or "")[:300])
        raise HTTPException(500,
            "A autorização funcionou, mas não consegui salvar o token. "
            "A tabela qb_tokens existe no Supabase? Detalhe: "
            + (r.text or "")[:200])


RECONECTAR = ("A autorização do QuickBooks expirou ou foi revogada. "
              "Abra /qb/connect para reconectar.")


def qb_token(codigo=None, refresh=None):
    """Troca código ou refresh por um token. Uma nova tentativa em falha passageira."""
    _, url = qb_endpoints()
    dados = ({"grant_type": "authorization_code", "code": codigo,
              "redirect_uri": QB_REDIRECT} if codigo else
             {"grant_type": "refresh_token", "refresh_token": refresh})
    ultimo = ""
    for tentativa in (1, 2):
        try:
            r = requests.post(url, data=dados, auth=(QB_ID, QB_SECRET),
                              headers={"Accept": "application/json"}, timeout=60)
        except requests.RequestException as e:
            ultimo = str(e)
            time.sleep(1.5)
            continue
        if r.ok:
            return r.json()
        corpo = (r.text or "")[:300]
        log.warning("QBO token erro %s | intuit_tid=%s | %s", r.status_code,
                    r.headers.get("intuit_tid", ""), corpo)
        # invalid_grant = refresh expirado ou acesso revogado: não adianta repetir
        if r.status_code == 400 and "invalid_grant" in corpo:
            _qb_cache.update({"access": None, "exp": 0})
            raise HTTPException(428, RECONECTAR)
        if r.status_code in (401, 403):
            raise HTTPException(428, RECONECTAR)
        ultimo = corpo
        if r.status_code < 500:
            break
        time.sleep(1.5)
    raise HTTPException(502, f"QuickBooks recusou o token: {ultimo}")


def qb_acesso(forcar=False):
    """Devolve (access_token, realm_id).

    O token de acesso dura 1 hora: guardamos em memória e só renovamos
    quando falta pouco. O refresh gira sozinho e é sempre regravado.
    """
    agora = time.time()
    if (not forcar and _qb_cache["access"] and _qb_cache["realm"]
            and agora < _qb_cache["exp"]):
        return _qb_cache["access"], _qb_cache["realm"]
    linha = qb_ler()
    if not linha or not linha.get("refresh_token"):
        raise HTTPException(428, "QuickBooks não está conectado. "
                                 "Abra /qb/connect uma vez para autorizar.")
    j = qb_token(refresh=linha["refresh_token"])
    novo = j.get("refresh_token")
    if novo and novo != linha["refresh_token"]:
        qb_gravar(linha["realm_id"], novo)
    dur = int(j.get("expires_in") or 3600)
    _qb_cache.update({"access": j["access_token"], "realm": linha["realm_id"],
                      "exp": agora + max(60, dur - 300)})
    return _qb_cache["access"], _qb_cache["realm"]


# ---------------------------------------------------------- chamadas
def qb_get(caminho, params=None):
    """Chama a API. Se o token tiver expirado, renova e tenta de novo uma vez."""
    p = dict(params or {})
    p["minorversion"] = QB_MINOR
    for tentativa in (1, 2):
        tok, realm = qb_acesso(forcar=(tentativa == 2))
        r = requests.get(f"{QB_API}/{realm}/{caminho}",
                         headers={"Authorization": "Bearer " + tok,
                                  "Accept": "application/json"},
                         params=p, timeout=90)
        tid = r.headers.get("intuit_tid", "")
        if r.ok:
            return r.json()
        log.warning("QBO erro %s em %s | intuit_tid=%s | %s",
                    r.status_code, caminho, tid, (r.text or "")[:400])
        if r.status_code == 401 and tentativa == 1:
            continue          # token venceu: renova e repete
        if r.status_code == 429:
            log.warning("QBO limite de chamadas atingido | intuit_tid=%s", tid)
            time.sleep(2)
            continue          # limite de chamadas: espera e repete
        raise HTTPException(502, f"QuickBooks ({r.status_code}) "
                                 f"[intuit_tid {tid or 'n/d'}]: {r.text[:200]}")
    raise HTTPException(502, "QuickBooks não respondeu.")


def qb_query(sql):
    return qb_get("query", {"query": sql}).get("QueryResponse", {})


def _esc_sql(v):
    """Escapa para a linguagem de consulta do QuickBooks (barra invertida)."""
    return (str(v or "").replace("\\", "\\\\").replace("'", "\\'"))


def _chave_busca(v):
    """Termo seguro para o LIKE: corta no apóstrofo.

    Endereços como "97 Lunn's Way" viram "97 Lunn", que já é específico o
    bastante e não depende de escape nenhum.
    """
    t = _re.sub(r"\s+", " ", str(v or "")).strip()
    if "'" in t or "\u2019" in t:
        corte = _re.split(r"['\u2019]", t)[0].strip()
        if len(corte) >= 5:
            return corte
    return t


# ---------------------------------------------------------- busca do projeto
def qb_por_estimate(num):
    """Tenta achar pelo número da estimate.

    O QuickBooks NÃO permite consultar pelo memo (PrivateNote não é
    pesquisável), então o caminho é a entidade Estimate pelo número do
    documento — só funciona se a estimate também existir dentro do QBO.
    Quando não existe, devolve None e quem manda é o endereço.
    """
    try:
        q = ("select Id, DocNumber, CustomerRef from Estimate "
             "where DocNumber = '" + _esc_sql(num) + "' maxresults 5")
        est = (qb_query(q).get("Estimate") or [])
        for e in est:
            ref = e.get("CustomerRef") or {}
            if ref.get("value"):
                return {"id": ref["value"], "nome": ref.get("name", ""),
                        "via": "estimate"}
    except HTTPException:
        pass
    return None


_inv_cache = {"quando": 0, "dados": None}


def qb_faturas_cache():
    """Guarda as faturas recentes por 10 min — usada para casar pelo memo."""
    agora = time.time()
    if _inv_cache["dados"] and (agora - _inv_cache["quando"]) < 600:
        return _inv_cache["dados"]
    d = qb_faturas_recentes()
    _inv_cache.update({"quando": agora, "dados": d})
    return d


def qb_por_memo(num):
    """Acha o projeto pelo número da estimate escrito no memo da fatura.

    O QuickBooks não deixa consultar o memo, então varremos as faturas que já
    baixamos. É a ligação mais confiável: independe do endereço, que muda
    quando a obra não é na casa onde o cliente mora.
    """
    n = str(num or "").strip()
    if not n:
        return None
    padrao = _re.compile(r"estimate\s*#?\s*" + _re.escape(n) + r"(?!\d)", _re.I)
    for i in qb_faturas_cache():
        if padrao.search(i.get("PrivateNote") or ""):
            ref = i.get("CustomerRef") or {}
            if ref.get("value"):
                return {"id": ref["value"], "nome": ref.get("name", ""),
                        "via": "estimate"}
    return None


# ---------------------------------------------------------- mão de obra
_tempo_cache = {"quando": 0, "dados": None}


def qb_tempo_recente(meses=24):
    """Todos os apontamentos de hora dos últimos meses."""
    from datetime import timedelta
    corte = (_date.today() - timedelta(days=int(meses * 30.5))).isoformat()
    todas, pos = [], 1
    for _ in range(6):
        q = ("select * from TimeActivity where TxnDate >= '" + corte + "' "
             "startposition " + str(pos) + " maxresults 1000")
        lote = qb_query(q).get("TimeActivity") or []
        todas += lote
        if len(lote) < 1000:
            break
        pos += 1000
    return todas


def qb_tempo_cache():
    agora = time.time()
    if _tempo_cache["dados"] and (agora - _tempo_cache["quando"]) < 600:
        return _tempo_cache["dados"]
    try:
        d = qb_tempo_recente()
    except HTTPException as e:
        log.warning("Não consegui ler as horas: %s", e.detail)
        d = []
    _tempo_cache.update({"quando": agora, "dados": d})
    return d


def _pessoa_de(t):
    for k in ("EmployeeRef", "VendorRef"):
        r = t.get(k) or {}
        if r.get("name"):
            return r["name"]
    return (t.get("NameOf") or "").strip() or "—"


_auto_cache = {"quando": 0, "dados": None}


def qb_rates_auto():
    """Descobre o valor/hora sozinho, sem ninguém digitar.

    Procura em três lugares, nesta ordem:
      1. CostRate gravado no próprio apontamento de hora
      2. HourlyRate do apontamento
      3. BillRate do cadastro do funcionário ou do prestador
    """
    agora = time.time()
    if _auto_cache["dados"] and (agora - _auto_cache["quando"]) < 600:
        return _auto_cache["dados"]

    achado = {}

    def guarda(nome, valor, origem):
        v = float(valor or 0)
        if nome and v > 0 and nome not in achado:
            achado[nome] = {"rate": v, "origem": origem}

    for t in qb_tempo_cache():
        n = _pessoa_de(t)
        guarda(n, t.get("CostRate"), "apontamento (CostRate)")
    for t in qb_tempo_cache():
        n = _pessoa_de(t)
        guarda(n, t.get("HourlyRate"), "apontamento (HourlyRate)")

    for entidade in ("Employee", "Vendor"):
        try:
            reg = qb_query("select * from " + entidade
                           + " where Active = true maxresults 500")
            for e in (reg.get(entidade) or []):
                nome = (e.get("DisplayName")
                        or " ".join(x for x in [e.get("GivenName"),
                                                e.get("FamilyName")] if x))
                guarda(nome, e.get("BillRate"), entidade + ".BillRate")
        except HTTPException as ex:
            log.warning("Não li %s: %s", entidade, ex.detail)

    _auto_cache.update({"quando": agora, "dados": achado})
    return achado


def qb_ler_rates():
    r = requests.get(f"{SUPABASE_URL}/rest/v1/qb_rates",
                     params={"select": "nome,rate"},
                     headers=qb_sb_headers(), timeout=30)
    linhas = r.json() if r.ok else []
    return {x["nome"]: float(x.get("rate") or 0) for x in linhas}


def qb_horas_projeto(cid):
    """Horas e custo de mão de obra de um projeto.

    O valor/hora vem da tabela qb_rates; se a pessoa não estiver lá, usa o
    que estiver gravado no próprio apontamento (CostRate/HourlyRate).
    """
    rates = qb_ler_rates()
    auto = qb_rates_auto()
    por_pessoa, horas_tot, custo_tot = {}, 0.0, 0.0
    for t in qb_tempo_cache():
        ref = (t.get("CustomerRef") or {}).get("value")
        if str(ref or "") != str(cid):
            continue
        h = float(t.get("Hours") or 0) + (float(t.get("Minutes") or 0) / 60.0)
        if h <= 0:
            continue
        nome = _pessoa_de(t)
        taxa = rates.get(nome)
        if not taxa:
            a = auto.get(nome)
            taxa = a["rate"] if a else 0.0
        d = por_pessoa.setdefault(nome, {"nome": nome, "horas": 0.0,
                                         "taxa": taxa, "custo": 0.0})
        d["horas"] += h
        d["custo"] += h * taxa
        horas_tot += h
        custo_tot += h * taxa
    lista = sorted(por_pessoa.values(), key=lambda x: -x["custo"])
    for d in lista:
        d["horas"] = round(d["horas"], 2)
        d["custo"] = round(d["custo"], 2)
    return {"horas": round(horas_tot, 2), "custo": round(custo_tot, 2),
            "pessoas": lista,
            "sem_taxa": [d["nome"] for d in lista if not d["taxa"]]}


@app.get("/qb/taxas")
def qb_taxas(authorization: str = Header(default="")):
    """Mostra o valor/hora encontrado de cada pessoa e a origem."""
    quem_e(authorization)
    manual = qb_ler_rates()
    auto = qb_rates_auto()
    horas = {}
    campos = set()
    for t in qb_tempo_cache():
        h = float(t.get("Hours") or 0) + (float(t.get("Minutes") or 0) / 60.0)
        n = _pessoa_de(t)
        if h > 0:
            horas[n] = horas.get(n, 0.0) + h
        campos.update(k for k in t.keys() if "ate" in k or "Rate" in k)
    saida = []
    for n, h in sorted(horas.items(), key=lambda x: -x[1]):
        a = auto.get(n)
        saida.append({"nome": n, "horas": round(h, 1),
                      "rate": manual.get(n) or (a["rate"] if a else 0),
                      "origem": ("cadastro manual" if manual.get(n)
                                 else (a["origem"] if a else "NÃO ENCONTRADO"))})
    return {"ok": True, "pessoas": saida,
            "campos_no_apontamento": sorted(campos)}


@app.get("/qb/pessoas")
def qb_pessoas(authorization: str = Header(default="")):
    """Quem apontou hora e quanto está cadastrado por hora."""
    quem_e(authorization)
    rates = qb_ler_rates()
    horas = {}
    for t in qb_tempo_cache():
        h = float(t.get("Hours") or 0) + (float(t.get("Minutes") or 0) / 60.0)
        if h <= 0:
            continue
        n = _pessoa_de(t)
        horas[n] = horas.get(n, 0.0) + h
    auto = qb_rates_auto()
    lista = []
    for n, v in sorted(horas.items(), key=lambda x: -x[1]):
        a = auto.get(n)
        lista.append({"nome": n, "horas": round(v, 1),
                      "rate": rates.get(n) or (a["rate"] if a else 0),
                      "origem": ("manual" if rates.get(n)
                                 else (a["origem"] if a else ""))})
    return {"ok": True, "pessoas": lista}


class RatesReq(BaseModel):
    rates: dict[str, float] = {}


@app.post("/qb/pessoas")
def qb_pessoas_salvar(req: RatesReq, authorization: str = Header(default="")):
    _, papel, _ = quem_e(authorization)
    if papel != "admin":
        raise HTTPException(403, "Só admin altera o custo por hora.")
    linhas = [{"nome": n, "rate": float(v or 0)} for n, v in req.rates.items()]
    if linhas:
        r = requests.post(f"{SUPABASE_URL}/rest/v1/qb_rates",
                          headers={**qb_sb_headers(),
                                   "Prefer": "resolution=merge-duplicates"},
                          json=linhas, timeout=30)
        if not r.ok:
            raise HTTPException(500, "Não consegui salvar: " + r.text[:200])
    return {"ok": True, "salvos": len(linhas)}


@app.get("/qb/buscar")
def qb_buscar(q: str = "", authorization: str = Header(default="")):
    """Lista projetos do QuickBooks para ligar na mão.

    Os projetos aqui se chamam "(Vendedor) Serviço - 26 Samoset Avenue":
    quem procura usa o ENDEREÇO, não o nome do cliente. Um LIKE literal
    falhava sempre que os dois lados escreviam "Road" e "Rd" de formas
    diferentes — então, quando o texto parece um endereço, procuro só
    pela parte que não varia (número + primeira palavra da rua) e
    ordeno o resultado aqui, onde dá para expandir as abreviações.
    """
    quem_e(authorization)
    bruto = (q or "").strip()
    if len(bruto) < 3:
        return {"ok": True, "projetos": []}

    num, palavras = _numero_e_rua(bruto)
    termos = []
    if num and palavras:
        termos.append(num + " " + palavras[0])     # "6 CARVER"
    direto = _chave_busca(bruto)
    if direto and direto not in termos:
        termos.append(direto)

    achados, vistos = [], set()
    for termo in termos:
        if len(termo) < 3:
            continue
        sql = ("select Id, DisplayName from Customer where Active = true "
               "and DisplayName like '%" + _esc_sql(termo) + "%' maxresults 30")
        try:
            lista = (qb_query(sql).get("Customer") or [])
        except HTTPException as e:
            if not achados:
                return {"ok": False, "motivo": str(e.detail)}
            break
        for c in lista:
            if c["Id"] in vistos:
                continue
            vistos.add(c["Id"])
            achados.append(c)
        if achados:
            break

    def pontos(c):
        """Quanto este projeto combina com o que foi digitado."""
        nome = _expande(c.get("DisplayName", ""))
        p = 0
        if num and num in nome:
            p += 3
        for w in palavras[:3]:
            if w in nome:
                p += 2
        for w in _expande(bruto):
            if w in nome:
                p += 1
        return p

    achados.sort(key=lambda c: -pontos(c))
    return {"ok": True, "projetos": [{"id": c["Id"],
                                      "nome": c.get("DisplayName", "")}
                                     for c in achados[:20]]}


_ABREV = {
    "AVE": "AVENUE", "AV": "AVENUE", "ST": "STREET", "STR": "STREET",
    "RD": "ROAD", "DR": "DRIVE", "LN": "LANE", "CT": "COURT",
    "CIR": "CIRCLE", "PL": "PLACE", "TER": "TERRACE", "TERR": "TERRACE",
    "HWY": "HIGHWAY", "BLVD": "BOULEVARD", "PKWY": "PARKWAY",
    "SQ": "SQUARE", "TRL": "TRAIL", "PSGE": "PASSAGE", "PSG": "PASSAGE",
    "XING": "CROSSING", "RT": "ROUTE", "EXT": "EXTENSION",
}


def _expande(t):
    """Mesma normalização do app: abreviação vira palavra inteira.

    Sem isto, "11 Bosuns Psge" no card nunca encontra "11 Bosuns Passage"
    no QuickBooks — era essa a causa de projeto "não encontrado" mesmo
    existindo.
    """
    p = _re.sub(r"[.,;:]+", " ", str(t or "").upper())
    p = _re.sub(r"\s+", " ", p).strip().split(" ")
    return [_ABREV.get(w, w) for w in p if w]


def _numero_e_rua(rua):
    """Devolve (número da casa, palavras da rua) já expandidas.

    O número nem sempre é a primeira coisa: "MCINTYRE 21 Hidden Valley"
    e "STAIRS - 6539 2 Daniel Lane" existem na agenda. Vale o primeiro
    número seguido de uma palavra.
    """
    p = _expande(rua)
    for i, w in enumerate(p):
        if not _re.fullmatch(r"\d+[A-Z]?", w):
            continue
        resto = p[i + 1:]
        if resto and _re.match(r"^[A-Z]", resto[0]):
            return w, resto
    return "", []


def _pontua(nome_qb, num, palavras, cidade):
    """Quanto um nome de projeto do QuickBooks combina com um endereço.

    Separado de qb_por_endereco para que a varredura em lote use
    EXATAMENTE a mesma regra do card. Duas implementações da mesma
    decisão divergem — foi o que já aconteceu com o down payment, onde a
    tela dizia uma coisa e o total somava outra.
    """
    nome = _expande(nome_qb)
    nnum, _nrua = _numero_e_rua(" ".join(nome))
    if nnum and nnum != num:
        return -1
    if num not in nome:
        return -1
    p = 0
    for w in palavras[:3]:
        if w in nome:
            p += 2
    if cidade:
        for w in _expande(cidade):
            if w in nome:
                p += 1
    return p


def _casa_na_lista(rua, cidade, clientes):
    """Acha o projeto para um endereço dentro de uma lista já carregada."""
    num, palavras = _numero_e_rua(rua or "")
    if not num or not palavras:
        return None, "endereço sem número de casa reconhecível"
    marcados = []
    for c in clientes:
        p = _pontua(c.get("DisplayName", ""), num, palavras, cidade)
        if p >= 2:
            marcados.append((p, c))
    if not marcados:
        return None, "nenhum projeto com este endereço"
    marcados.sort(key=lambda m: -m[0])
    if len(marcados) > 1 and marcados[0][0] == marcados[1][0]:
        return marcados[0][1], "mais de um projeto empatado"
    return marcados[0][1], ""


def qb_todos_clientes():
    """Todos os projetos ativos do QuickBooks, em páginas de 1000."""
    fora, pos = [], 1
    for _ in range(20):
        q = ("select Id, DisplayName from Customer where Active = true "
             "startposition " + str(pos) + " maxresults 1000")
        lote = qb_query(q).get("Customer") or []
        fora += lote
        if len(lote) < 1000:
            break
        pos += 1000
    return fora


class VarreduraReq(BaseModel):
    obras: list = []


@app.post("/qb/varredura")
def qb_varredura(req: VarreduraReq, authorization: str = Header(default="")):
    """Diz, para cada obra da agenda, se ela acha projeto no QuickBooks.

    Recebe a lista de obras do app e casa TODAS contra os projetos do
    QuickBooks de uma vez. Fazer uma chamada por obra levaria minutos e
    derrubaria o limite da Intuit; aqui é uma consulta e o resto em
    memória.
    """
    quem_e(authorization)
    try:
        clientes = qb_todos_clientes()
    except HTTPException as e:
        return {"ok": False, "motivo": str(e.detail)}

    porid = {str(c["Id"]): c.get("DisplayName", "") for c in clientes}
    saida = []
    for o in (req.obras or []):
        addr = (o.get("addr") or "").strip()
        rua = addr.split(",")[0].strip()
        cid = ""
        partes = [x.strip() for x in addr.split(",") if x.strip()]
        if len(partes) >= 2:
            cid = _re.sub(r"\s+[A-Z]{2}(\s+\d{5}(-\d{4})?)?$", "",
                          partes[1]).strip()
        qbid = str(o.get("qbid") or "").strip()
        if qbid:
            saida.append({"cliente": o.get("client", ""), "addr": addr,
                          "estado": "ligado à mão",
                          "projeto": porid.get(qbid, "(id " + qbid + ")"),
                          "motivo": ""})
            continue
        achado, motivo = _casa_na_lista(rua, cid, clientes)
        saida.append({"cliente": o.get("client", ""), "addr": addr,
                      "estado": "achou" if achado else "NÃO ACHOU",
                      "projeto": achado.get("DisplayName", "") if achado else "",
                      "motivo": motivo})

    nao = [x for x in saida if x["estado"] == "NÃO ACHOU"]
    return {"ok": True,
            "projetos_no_quickbooks": len(clientes),
            "obras": len(saida),
            "nao_acharam": len(nao),
            "linhas": saida}


def qb_por_endereco(rua, cidade=""):
    """Acha o projeto pelo endereço que está dentro do nome do projeto.

    Estratégia: procurar no QuickBooks só pela parte que não varia —
    número + primeira palavra da rua — e conferir o resto aqui, onde dá
    para expandir abreviações. Procurar a rua inteira falhava sempre que
    os dois lados escreviam "Passage" e "Psge" de formas diferentes.
    """
    num, palavras = _numero_e_rua(rua)
    if not num or not palavras:
        return None

    # A busca precisa de algo específico. Uma palavra basta na maioria;
    # se for curtinha ("A", "Old"), usa duas.
    quantas = 1 if len(palavras[0]) >= 4 else 2
    alvo = _chave_busca(num + " " + " ".join(palavras[:quantas]))
    if len(alvo) < 4:
        return None

    vistos, lista = set(), []
    for termo in (alvo, num + " " + palavras[0]):
        termo = _chave_busca(termo)
        if termo in vistos or len(termo) < 4:
            continue
        vistos.add(termo)
        q = ("select Id, DisplayName from Customer where Active = true "
             "and DisplayName like '%" + _esc_sql(termo) + "%' maxresults 30")
        try:
            lista += (qb_query(q).get("Customer") or [])
        except HTTPException:
            pass
        if lista:
            break
    if not lista:
        return None

    # A mesma função que a varredura usa. Uma regra, um lugar: duas
    # implementações divergem e aí a varredura diz que acha e o card não.
    marcados = [(_pontua(x.get("DisplayName", ""), num, palavras, cidade),
                 i, x) for i, x in enumerate(lista)]
    marcados = [m for m in marcados if m[0] >= 2]      # ao menos a rua bate
    if not marcados:
        return None
    marcados.sort(key=lambda m: (-m[0], m[1]))
    x = marcados[0][2]
    return {"id": x["Id"], "nome": x.get("DisplayName", ""), "via": "endereco",
            "outros": [y[2].get("DisplayName", "") for y in marcados[1:5]]}


# ---------------------------------------------------------- números
def qb_faturas(cid):
    q = ("select Id, DocNumber, TotalAmt, Balance, TxnDate, DueDate, PrivateNote "
         "from Invoice where CustomerRef = '" + _esc_sql(cid) + "' maxresults 200")
    inv = (qb_query(q).get("Invoice") or [])
    faturado = sum(float(i.get("TotalAmt") or 0) for i in inv)
    saldo = sum(float(i.get("Balance") or 0) for i in inv)
    itens = [{"id": i.get("Id"),
              "num": i.get("DocNumber"), "valor": float(i.get("TotalAmt") or 0),
              "saldo": float(i.get("Balance") or 0), "data": i.get("TxnDate"),
              "vence": i.get("DueDate"), "memo": i.get("PrivateNote", "")}
             for i in inv]

    def _ordem(x):
        n = str(x.get("num") or "")
        return (x.get("data") or "", int(n) if n.isdigit() else 0, n)
    itens.sort(key=_ordem)                   # mesma data: pelo número da fatura
    return {"faturado": faturado, "saldo": saldo, "recebido": faturado - saldo,
            "faturas": itens}


def _pl_valor(rows, alvo):
    """Varre o relatório e devolve o total do grupo pedido."""
    for row in (rows or []):
        if row.get("group") == alvo:
            col = ((row.get("Summary") or {}).get("ColData") or [])
            if len(col) > 1:
                try:
                    return float(str(col[1].get("value") or 0).replace(",", ""))
                except ValueError:
                    return 0.0
        filhos = (row.get("Rows") or {}).get("Row")
        if filhos:
            v = _pl_valor(filhos, alvo)
            if v is not None:
                return v
    return None


def qb_custos(cid):
    """Lucro do projeto pelo relatório de P&L filtrado por aquele projeto."""
    rel = qb_get("reports/ProfitAndLoss",
                 {"customer": cid, "start_date": "2015-01-01",
                  "end_date": _date.today().isoformat(),
                  "accounting_method": "Accrual"})
    linhas = (rel.get("Rows") or {}).get("Row") or []
    receita = _pl_valor(linhas, "Income") or 0.0
    cogs = _pl_valor(linhas, "COGS") or 0.0
    desp = _pl_valor(linhas, "Expenses") or 0.0
    liquido = _pl_valor(linhas, "NetIncome")
    custos = cogs + desp
    if liquido is None:
        liquido = receita - custos
    return {"receita": receita, "custos": custos, "cogs": cogs,
            "despesas": desp, "lucro": liquido}


# ---------------------------------------------------------- rotas
@app.get("/qb/connect")
def qb_connect(projetos: int = 0):
    if not QB_ID or not SERVICE_URL:
        raise HTTPException(500, "Faltam QB_CLIENT_ID / SERVICE_URL no Render.")
    estado = _secrets.token_urlsafe(24)
    _qb_estado[estado] = time.time()
    # limpa estados velhos (mais de 15 min)
    for k in [k for k, v in _qb_estado.items() if time.time() - v > 900]:
        _qb_estado.pop(k, None)
    auth_url, _ = qb_endpoints()
    url = (auth_url + "?client_id=" + QB_ID +
           "&response_type=code&scope=" + requests.utils.quote(
               "com.intuit.quickbooks.accounting" +
               (" " + QB_SCOPE_PROJ if projetos else ""), safe="") +
           "&redirect_uri=" + requests.utils.quote(QB_REDIRECT, safe="") +
           "&state=" + estado)
    return RedirectResponse(url)


@app.get("/qb/callback")
def qb_callback(code: str = "", state: str = "", realmId: str = ""):
    if not code or not realmId:
        return HTMLResponse("<h3>Autorização cancelada.</h3>", status_code=400)
    # CSRF: o state tem que ser um que nós mesmos criamos
    if not state or state not in _qb_estado:
        return HTMLResponse(
            "<div style='font-family:system-ui;padding:40px;text-align:center'>"
            "<h2>Pedido inválido</h2><p>O código de segurança (state) não confere. "
            "Comece de novo em <a href='/qb/connect'>/qb/connect</a>.</p></div>",
            status_code=400)
    _qb_estado.pop(state, None)
    j = qb_token(codigo=code)
    qb_gravar(realmId, j.get("refresh_token"))
    return HTMLResponse(
        "<div style='font-family:system-ui;padding:40px;text-align:center'>"
        "<h2>QuickBooks conectado</h2>"
        "<p>Empresa " + realmId + ". Pode fechar esta aba.</p></div>")


@app.get("/qb/disconnect")
def qb_disconnect():
    """A Intuit exige um endereço de desconexão. Apaga o token guardado."""
    try:
        requests.delete(f"{SUPABASE_URL}/rest/v1/qb_tokens",
                        params={"id": "eq.1"}, headers=qb_sb_headers(),
                        timeout=30)
    except Exception:
        pass
    _qb_cache.update({"access": None, "exp": 0, "realm": None})
    return HTMLResponse(
        "<div style='font-family:system-ui;padding:40px;text-align:center'>"
        "<h2>QuickBooks disconnected</h2>"
        "<p>PLJ Schedule no longer has access to your QuickBooks data.</p>"
        "<p><a href='/qb/connect'>Connect again</a></p></div>")


@app.get("/qb/status")
def qb_status():
    linha = qb_ler()
    if not linha:
        return {"conectado": False,
                "motivo": "Nenhum token salvo. Rode o qb_tokens.sql no Supabase "
                          "e depois abra /qb/connect de novo."}
    try:
        tok, realm = qb_acesso()
        info = qb_get("companyinfo/" + realm).get("CompanyInfo", {})
        return {"conectado": True, "realm": realm,
                "empresa": info.get("CompanyName", "")}
    except HTTPException as e:
        return {"conectado": False, "erro": e.detail}


CAMPOS_INV = ("Id, DocNumber, CustomerRef, TotalAmt, Balance, TxnDate, "
              "DueDate, PrivateNote")


_CF_OK = {"v": True}      # a consulta aceita CustomField na lista de campos?


def _campos_inv():
    return CAMPOS_INV + (", CustomField" if _CF_OK["v"] else "")


def qb_tipo_pagamento(inv):
    """Valor do campo personalizado "Payment Type" da invoice ("" se não tiver).

    Com minorversion 70+ o QuickBooks devolve os campos personalizados em
    CustomField, cada um com Name e o valor em StringValue. Se o nome vier
    vazio, a variável QB_CF_PAYMENT_TYPE pode dizer o DefinitionId do campo."""
    defid = os.environ.get("QB_CF_PAYMENT_TYPE", "").strip()
    for cf in (inv.get("CustomField") or []):
        nome = str(cf.get("Name") or "")
        if _re_pl.search(r"payment\s*type", nome, _re_pl.I) or (defid and str(cf.get("DefinitionId")) == defid):
            return str(cf.get("StringValue") or cf.get("EnumValue") or cf.get("Value") or "").strip()
    return ""


def qb_faturas_recentes(meses=18):
    """Faturas dos últimos meses + qualquer uma antiga ainda em aberto.

    Traz também as já pagas, porque a planilha precisa mostrar 'Pago'.
    Pagina de mil em mil, que é o teto do QuickBooks por consulta.
    """
    from datetime import timedelta
    corte = (_date.today() - timedelta(days=int(meses * 30.5))).isoformat()
    vistas, todas = set(), []

    def junta(lista):
        for i in lista:
            k = i.get("Id")
            if k and k not in vistas:
                vistas.add(k)
                todas.append(i)

    pos = 1
    for _ in range(6):
        q = (f"select {_campos_inv()} from Invoice where TxnDate >= '{corte}' "
             f"order by TxnDate startposition {pos} maxresults 1000")
        try:
            lote = qb_query(q).get("Invoice") or []
        except HTTPException:
            if not _CF_OK["v"]:
                raise
            _CF_OK["v"] = False            # QuickBooks recusou CustomField: segue sem
            log.warning("Invoice: consulta com CustomField recusada; seguindo sem Payment Type")
            q = (f"select {_campos_inv()} from Invoice where TxnDate >= '{corte}' "
                 f"order by TxnDate startposition {pos} maxresults 1000")
            lote = qb_query(q).get("Invoice") or []
        junta(lote)
        if len(lote) < 1000:
            break
        pos += 1000

    # em aberto mais antigas que o corte
    q2 = (f"select {_campos_inv()} from Invoice where Balance > '0' "
          f"and TxnDate < '{corte}' maxresults 1000")
    try:
        junta(qb_query(q2).get("Invoice") or [])
    except HTTPException:
        pass
    return todas


def _pl_por_coluna(linhas, alvo, qtd):
    """Acha a linha de um grupo e devolve os valores de cada coluna."""
    for row in (linhas or []):
        if row.get("group") == alvo:
            col = ((row.get("Summary") or {}).get("ColData") or [])
            out = []
            for i in range(qtd):
                v = col[i].get("value") if i < len(col) else ""
                try:
                    out.append(float(str(v or 0).replace(",", "")))
                except ValueError:
                    out.append(0.0)
            return out
        filhos = (row.get("Rows") or {}).get("Row")
        if filhos:
            v = _pl_por_coluna(filhos, alvo, qtd)
            if v is not None:
                return v
    return None


def qb_margens():
    """Receita, custo e margem de TODOS os projetos numa única chamada.

    Usa o P&L quebrado por cliente (summarize_column_by=Customers), em vez de
    um relatório por obra — seriam dezenas de chamadas.
    """
    rel = qb_get("reports/ProfitAndLoss",
                 {"summarize_column_by": "Customers",
                  "start_date": "2015-01-01",
                  "end_date": _date.today().isoformat(),
                  "accounting_method": "Accrual"})
    cols = (rel.get("Columns") or {}).get("Column") or []
    titulos = [c.get("ColTitle") or "" for c in cols]
    n = len(titulos)
    linhas = (rel.get("Rows") or {}).get("Row") or []
    receita = _pl_por_coluna(linhas, "Income", n) or [0.0] * n
    cogs = _pl_por_coluna(linhas, "COGS", n) or [0.0] * n
    desp = _pl_por_coluna(linhas, "Expenses", n) or [0.0] * n
    liq = _pl_por_coluna(linhas, "NetIncome", n)

    saida = {}
    for i, t in enumerate(titulos):
        if not t or t.lower() in ("total", ""):
            continue
        r = receita[i] if i < len(receita) else 0.0
        c = (cogs[i] if i < len(cogs) else 0.0) + (desp[i] if i < len(desp) else 0.0)
        l = (liq[i] if (liq and i < len(liq)) else (r - c))
        saida[t] = {"receita": round(r, 2), "custos": round(c, 2),
                    "lucro": round(l, 2),
                    "margem": (round((l / r) * 100, 1) if r else None),
                    "pct_gasto": (round((c / r) * 100, 1) if r else None)}
    return saida


_obras_cache = {"t": 0, "dados": None}


def _pl_obras_parse(rel):
    """Lê um P&L quebrado por cliente e devolve {projeto: {id, receita, custos{conta: valor}}}."""
    cols = (rel.get("Columns") or {}).get("Column") or []
    titulos, ids = [], []
    for c in cols:
        titulos.append(c.get("ColTitle") or "")
        meta = {m.get("Name"): m.get("Value") for m in (c.get("MetaData") or [])}
        ids.append(meta.get("ColKey") or "")
    n = len(titulos)

    def num(v):
        try:
            return float(str(v or 0).replace(",", ""))
        except ValueError:
            return 0.0
    contas = []          # (grupo, nome da conta, [valores por coluna])

    def varre(rows, grupo):
        for r in (rows or []):
            g = r.get("group") or ""
            gr = grupo or (g if g in ("Income", "COGS", "Expenses", "OtherIncome",
                                      "OtherExpenses") else "")
            filhos = (r.get("Rows") or {}).get("Row")
            if r.get("type") == "Data" and r.get("ColData"):
                cd = r["ColData"]
                contas.append((gr, cd[0].get("value") or "",
                               [num(cd[i].get("value")) if i < len(cd) else 0.0
                                for i in range(n)]))
            if filhos:
                varre(filhos, gr)
            # conta-mãe com valor próprio: vem no Header da seção
            if filhos and r.get("Header") and gr:
                cd = (r.get("Header") or {}).get("ColData") or []
                vals = [num(cd[i].get("value")) if i < len(cd) else 0.0 for i in range(n)]
                if any(vals[1:]):
                    contas.append((gr, (cd[0].get("value") if cd else "") or "", vals))
    varre((rel.get("Rows") or {}).get("Row") or [], "")
    saida, nomes = {}, set()
    for i in range(1, n):
        t = titulos[i]
        if not t or t.lower() == "total":
            continue
        receita = sum(c[2][i] for c in contas if c[0] in ("Income", "OtherIncome"))
        custos = {}
        for g, nome, vals in contas:
            if g in ("COGS", "Expenses", "OtherExpenses") and vals[i]:
                custos[nome] = round(custos.get(nome, 0.0) + vals[i], 2)
                nomes.add(nome)
        if receita or custos:
            saida[t] = {"projeto": t, "id": ids[i], "receita": round(receita, 2), "custos": custos}
    return saida, nomes


OBRAS_DESDE = os.environ.get("OBRAS_DESDE", "2025-01-01")


def qb_custos_por_projeto():
    """Custo e receita de cada projeto, por conta, desde OBRAS_DESDE (competência).

    O P&L de todos os clientes de uma vez é grande demais para o QuickBooks
    ("Report too large"). Então pede em lotes de clientes; um lote que ainda
    for grande é dividido ao meio até caber.
    """
    from concurrent.futures import ThreadPoolExecutor
    ids, pos = [], 1
    for _ in range(30):
        lote = qb_query("select Id from Customer startposition " + str(pos) +
                        " maxresults 1000").get("Customer") or []
        ids += [str(c.get("Id")) for c in lote if c.get("Id")]
        if len(lote) < 1000:
            break
        pos += 1000
    qb_acesso()                       # renova o token antes das chamadas em paralelo
    hoje = _date.today().isoformat()

    def pede(grupo):
        try:
            rel = qb_get("reports/ProfitAndLoss",
                         {"summarize_column_by": "Customers", "customer": ",".join(grupo),
                          "start_date": OBRAS_DESDE, "end_date": hoje,
                          "accounting_method": "Accrual"})
            return [_pl_obras_parse(rel)]
        except HTTPException as e:
            if ("too large" in str(e.detail).lower() or "10100" in str(e.detail)) and len(grupo) > 1:
                m = len(grupo) // 2
                return pede(grupo[:m]) + pede(grupo[m:])
            raise
    lotes = [ids[i:i + 60] for i in range(0, len(ids), 60)]
    projetos, nomes = {}, set()
    with ThreadPoolExecutor(max_workers=4) as ex:
        for partes in ex.map(pede, lotes):
            for proj, nm in partes:
                projetos.update(proj)
                nomes |= nm
    # Mão de obra = "Hourly time cost" do projeto no QuickBooks: horas lançadas
    # (TimeActivity) x custo por hora de cada funcionário. Isso não aparece no
    # P&L do projeto, por isso vem à parte.
    horas_err = ""
    try:
        por_cli = qb_custo_horas(OBRAS_DESDE)
    except HTTPException as e:
        por_cli, horas_err = {}, str(e.detail)
    por_id = {p["id"]: p for p in projetos.values() if p.get("id")}
    for cid, h in por_cli.items():
        p = por_id.get(cid)
        if not p:
            p = {"projeto": h["nome"], "id": cid, "receita": 0.0, "custos": {}}
            projetos[h["nome"] + "#" + cid] = p
            por_id[cid] = p
        p["custos"]["Hourly time cost"] = round(h["custo"], 2)
        p["horas"] = round(h["horas"], 2)
        p["horas_det"] = h["por_pessoa"]
    nomes.add("Hourly time cost")
    return {"projetos": list(projetos.values()), "contas_custo": sorted(nomes),
            "desde": OBRAS_DESDE, "clientes": len(ids), "horas_erro": horas_err}


def qb_custo_horas(desde):
    """Custo das horas lançadas por projeto: soma de horas x custo/hora da pessoa.

    Usa o custo/hora gravado no próprio lançamento quando existe (CostRate) e,
    se não, o custo/hora do cadastro do funcionário (ou do fornecedor).
    """
    def todos(sql_base):
        out, pos = [], 1
        for _ in range(60):
            lote = qb_query(sql_base + " startposition " + str(pos) + " maxresults 1000")
            chave = next((k for k in lote if isinstance(lote.get(k), list)), None)
            itens = lote.get(chave) or [] if chave else []
            out += itens
            if len(itens) < 1000:
                break
            pos += 1000
        return out

    def f(v):
        try:
            return float(v or 0)
        except (TypeError, ValueError):
            return 0.0
    taxa = {}
    # CostRate não pode ir no SELECT (o QuickBooks devolve QueryProcessingError)
    for e in todos("select * from Employee"):
        taxa["E" + str(e.get("Id"))] = f(e.get("CostRate"))
    try:
        for v in todos("select * from Vendor"):
            taxa["V" + str(v.get("Id"))] = f(v.get("CostRate"))
    except HTTPException:
        pass
    por = {}
    for t in todos("select * from TimeActivity where TxnDate >= '" + _esc_sql(desde) + "'"):
        cli = t.get("CustomerRef") or {}
        cid = str(cli.get("value") or "")
        if not cid:
            continue
        horas = f(t.get("Hours")) + f(t.get("Minutes")) / 60.0
        if not horas and t.get("StartTime") and t.get("EndTime"):
            try:
                ini = _dt.fromisoformat(str(t["StartTime"])[:19])
                fim = _dt.fromisoformat(str(t["EndTime"])[:19])
                horas = max(0.0, (fim - ini).total_seconds() / 3600.0
                            - f(t.get("BreakHours")) - f(t.get("BreakMinutes")) / 60.0)
            except ValueError:
                horas = 0.0
        if (t.get("NameOf") or "") == "Vendor":
            pref, ref = "V", t.get("VendorRef") or {}
        else:
            pref, ref = "E", t.get("EmployeeRef") or {}
        rate = f(t.get("CostRate")) or taxa.get(pref + str(ref.get("value") or ""), 0.0)
        d = por.setdefault(cid, {"nome": cli.get("name") or "", "horas": 0.0,
                                 "custo": 0.0, "por_pessoa": {}})
        d["horas"] += horas
        d["custo"] += horas * rate
        nome = ref.get("name") or "?"
        d["por_pessoa"][nome] = round(d["por_pessoa"].get(nome, 0.0) + horas * rate, 2)
    return por


@app.get("/fin/obras")
def fin_obras(authorization: str = Header(default=""), forcar: int = 0):
    """Custo e lucro de cada projeto por conta, para o painel de obras."""
    so_financeiro(authorization)
    agora = time.time()
    if forcar or not _obras_cache["dados"] or agora - _obras_cache["t"] > 600:
        _obras_cache.update(t=agora, dados=qb_custos_por_projeto())
    return {"ok": True, **_obras_cache["dados"],
            "atualizado": _dt.utcfromtimestamp(_obras_cache["t"]).isoformat() + "Z"}


_PREV_RX = _re.compile(r"^\s*([A-Za-z][A-Za-z0-9 &/.'()+-]*?)\s*[-–:=]\s*\$?\s*(-?[\d,]+(?:\.\d+)?)\s*(?:[-–]\s*(-?[\d.,]+)\s*%)?\s*$")


def parse_previsao(txt):
    """Nota de previsão da Luisa no JobNimbus, uma linha por item:

        Barn - 13,798.41
        Labor - 10,000.00
        ...
        Cost - 28,530.83
        Estimate - 53,000.00
        Profit - 24,469.17 - 46%

    Devolve None se a nota não tiver Cost e Estimate (não é previsão).
    """
    itens, cost, est, profit, pct = [], None, None, None, None
    txt = _re.sub(r"(?i)<br\s*/?>|</p>|</div>|</li>", "\n", str(txt or ""))
    for ln in txt.replace("\r", "").split("\n"):
        ln = _re.sub(r"<[^>]+>", " ", ln).replace("&nbsp;", " ").strip()
        m = _PREV_RX.match(ln)
        if not m:
            continue
        nome = m.group(1).strip()
        try:
            val = float(m.group(2).replace(",", ""))
        except ValueError:
            continue
        n = nome.lower()
        if n in ("cost", "costs", "total cost"):
            cost = val
        elif n in ("estimate", "estimated", "contract", "price"):
            est = val
        elif n.startswith("profit"):
            profit = val
            if m.group(3):
                try:
                    pct = float(m.group(3).replace(",", "."))
                except ValueError:
                    pass
        else:
            itens.append({"nome": nome, "valor": val})
    if cost is None or est is None:
        return None
    if profit is None:
        profit = est - cost
    if pct is None and est:
        pct = round(100 * profit / est, 1)
    return {"itens": itens, "custo": cost, "estimate": est, "lucro": profit, "pct": pct}


_prev_cache = {"t": 0, "dados": None}


@app.get("/jn/previsoes")
def jn_previsoes(authorization: str = Header(default=""), forcar: int = 0):
    """Previsão de gastos de cada job (a nota com Cost / Estimate / Profit).

    Vale a nota mais recente de cada job. Vem com o endereço do job para o
    painel ligar ao card do schedule.
    """
    quem_e(authorization)
    agora = time.time()
    if not forcar and _prev_cache["dados"] and agora - _prev_cache["t"] < 900:
        return _prev_cache["dados"]
    desde = int(time.mktime(_date(2025, 1, 1).timetuple()))
    flt = json.dumps({"must": [{"term": {"record_type_name": "Note"}},
                               {"range": {"date_created": {"gte": desde}}}]})
    por_job, inicio = {}, 0
    for _ in range(40):
        r = requests.get(f"{JN_BASE}/activities", headers=jn_headers(),
                         params={"filter": flt, "size": 1000, "from": inicio},
                         timeout=90)
        if not r.ok:
            raise HTTPException(502, f"JobNimbus falhou ({r.status_code}): {r.text[:200]}")
        corpo = r.json() or {}
        lote = corpo.get("activity") or corpo.get("results") or []
        for a in lote:
            txt = str(a.get("note") or "")
            if "estimate" not in txt.lower() or "cost" not in txt.lower():
                continue
            pv = parse_previsao(txt)
            if not pv:
                continue
            prim = a.get("primary") or {}
            jid = str(prim.get("id") or "")
            if not jid:
                continue
            quando = float(a.get("date_created") or 0)
            if jid in por_job and por_job[jid]["quando"] >= quando:
                continue
            por_job[jid] = {"job_id": jid, "job": prim.get("name") or "",
                            "por": a.get("created_by_name") or "", "quando": quando, **pv}
        inicio += len(lote)
        if not lote or inicio >= int(corpo.get("count") or 0):
            break
    # endereço de cada job, para casar com o card do schedule
    if por_job:
        campos = "jnid,address_line1,city,state_text"
        ini = 0
        for _ in range(40):
            r = requests.get(f"{JN_BASE}/jobs", headers=jn_headers(),
                             params={"size": 1000, "from": ini, "fields": campos}, timeout=60)
            if not r.ok:
                break
            corpo = r.json() or {}
            lote = corpo.get("results") or []
            for j in lote:
                d = por_job.get(str(j.get("jnid") or ""))
                if d:
                    d["endereco"] = ", ".join(x for x in [str(j.get("address_line1") or "").strip(),
                                                         str(j.get("city") or "").strip()] if x)
            ini += len(lote)
            if not lote or ini >= int(corpo.get("count") or 0):
                break
    dados = {"ok": True, "qtd": len(por_job), "previsoes": list(por_job.values())}
    _prev_cache.update(t=agora, dados=dados)
    return dados


@app.get("/jn/notas")
def jn_notas(authorization: str = Header(default=""), q: str = "", size: int = 100):
    """Notas recentes do JobNimbus (para achar o formato da previsão da Luisa).

    q: só devolve notas que contenham esse texto (sem diferenciar maiúsculas).
    """
    quem_e(authorization)
    flt = json.dumps({"must": [{"term": {"record_type_name": "Note"}}]})
    r = requests.get(f"{JN_BASE}/activities", headers=jn_headers(),
                     params={"filter": flt, "size": max(1, min(int(size), 500)),
                             "sort_field": "date_created", "sort_direction": "desc"},
                     timeout=60)
    if not r.ok:
        raise HTTPException(502, f"JobNimbus falhou ({r.status_code}): {r.text[:200]}")
    saida = []
    for a in (r.json() or {}).get("activity") or (r.json() or {}).get("results") or []:
        txt = str(a.get("note") or "")
        if q and q.lower() not in txt.lower():
            continue
        prim = a.get("primary") or {}
        saida.append({"data": a.get("date_created"), "por": a.get("created_by_name"),
                      "job": prim.get("name") or "", "job_id": prim.get("id") or "",
                      "tipo": prim.get("type") or "", "nota": txt[:2000]})
    return {"ok": True, "qtd": len(saida), "notas": saida}


@app.get("/qb/margens")
def qb_margens_rota(authorization: str = Header(default="")):
    quem_e(authorization)
    try:
        rel = qb_get("reports/ProfitAndLoss",
                     {"summarize_column_by": "Customers",
                      "start_date": "2015-01-01",
                      "end_date": _date.today().isoformat(),
                      "accounting_method": "Accrual"})
        cols = (rel.get("Columns") or {}).get("Column") or []
        titulos = [c.get("ColTitle") or "" for c in cols]
        grupos = []

        def varre(rows, nivel=0):
            for r in (rows or []):
                g = r.get("group") or r.get("type") or ""
                if g:
                    grupos.append(g)
                f = (r.get("Rows") or {}).get("Row")
                if f and nivel < 2:
                    varre(f, nivel + 1)
        varre((rel.get("Rows") or {}).get("Row") or [])
        return {"ok": True, "projetos": qb_margens(),
                "debug": {"colunas": titulos[:12], "qtd_colunas": len(titulos),
                          "grupos": sorted(set(grupos))[:14]}}
    except HTTPException as e:
        return {"ok": False, "motivo": str(e.detail)}


import threading as _thr
_ABERTAS = {"t": 0.0, "dados": None}
_ABERTAS_LOCK = _thr.Lock()


@app.get("/qb/invoice/campos")
def qb_invoice_campos(num: str = "", authorization: str = Header(default="")):
    """Conferência: os campos personalizados de uma invoice e o Payment Type lido."""
    quem_e(authorization)
    if not num:
        raise HTTPException(400, "Falta num.")
    x = (qb_query("select * from Invoice where DocNumber = '" + _esc_sql(num) + "'").get("Invoice") or [])
    if not x:
        raise HTTPException(404, "Invoice não encontrada.")
    i = x[0]
    return {"ok": True, "num": num, "memo": i.get("PrivateNote", ""),
            "custom_field": i.get("CustomField") or [], "payment_type": qb_tipo_pagamento(i),
            "lista_aceita_customfield": _CF_OK["v"]}


@app.get("/qb/abertas")
def qb_abertas(authorization: str = Header(default=""), forcar: int = 0):
    """Todas as faturas em aberto, somadas por projeto.

    Cada leitura leva ~5 s no QuickBooks e várias pessoas (celulares dos PMs,
    TVs) pedem ao mesmo tempo: os pedidos faziam fila e o celular ficava em
    "loading". Agora a resposta fica guardada por 60 s e quem chega enquanto
    ela está sendo montada espera a mesma leitura, em vez de abrir outra."""
    quem_e(authorization)          # basta estar cadastrado no schedule
    c = _ABERTAS
    if not forcar and c["dados"] and time.time() - c["t"] < 60:
        return c["dados"]
    with _ABERTAS_LOCK:
        if not forcar and c["dados"] and time.time() - c["t"] < 60:
            return c["dados"]
        out = _qb_abertas_calc()
        _ABERTAS.update({"t": time.time(), "dados": out})
        return out


def _qb_abertas_calc():
    inv = qb_faturas_recentes()
    por = {}
    for i in inv:
        ref = i.get("CustomerRef") or {}
        nome = ref.get("name") or ""
        cid = ref.get("value") or ""
        if not nome:
            continue
        d = por.setdefault(nome, {"projeto": nome, "id": cid,
                                  "saldo": 0.0, "faturado": 0.0, "qtd": 0,
                                  "vence": None, "faturas": []})
        saldo = float(i.get("Balance") or 0)
        d["saldo"] += saldo
        d["faturado"] += float(i.get("TotalAmt") or 0)
        d["qtd"] += 1
        v = i.get("DueDate")
        if v and (d["vence"] is None or v < d["vence"]):
            d["vence"] = v
        d["faturas"].append({"num": i.get("DocNumber"),
                             "valor": round(float(i.get("TotalAmt") or 0), 2),
                             "saldo": round(saldo, 2),
                             "data": i.get("TxnDate"), "vence": v,
                             "memo": i.get("PrivateNote", ""),
                             "tipo_pg": qb_tipo_pagamento(i)})
    # Parcelas do plano (Notes do projeto) que ainda não viraram invoice.
    # O app só usa as que têm "Collect on" marcado no card.
    try:
        notas = qb_notes_projetos()
    except HTTPException as e:
        log.warning("Notes dos projetos: %s", e.detail)
        notas = {}
    por_id = {d["id"]: d for d in por.values() if d["id"]}
    fontes = dict(notas)
    try:
        gql = qb_notas_projetos_gql()
    except Exception:
        gql = {}
    if gql:
        for d in por.values():
            t = gql.get(_nome_chave(d["projeto"]))
            if t and d["id"] and d["id"] not in fontes:
                fontes[d["id"]] = {"nome": d["projeto"], "notes": t}
    for cid, c in _PLANO_CARD.items():           # planos lidos ao abrir o card
        if cid not in fontes and time.time() - c["t"] < 7 * 86400:
            if c["plano"].get("multi"):
                pl = c["plano"]
                fontes[cid] = {"nome": "", "pronto": {"estimate": pl.get("estimate"), "total": pl.get("total"),
                                                     "pendentes": pl.get("pendentes") or [], "multi": True}}
            else:
                fontes[cid] = {"nome": "", "plano": c["plano"]}
    # Sem plano escrito: divisão padrão sobre a estimate aceita do projeto
    try:
        ests = qb_estimates_ativas()
    except HTTPException:
        ests = {}
    for cid, lista in ests.items():
        if cid in fontes:
            continue
        if cid not in por_id and not any(x[3] == "accepted" for x in lista):
            continue
        lista = sorted(lista, key=lambda x: (x[4], x[1]))
        if len(lista) == 1:
            nome, num, tot, st, _dt = lista[0]
            fontes[cid] = {"nome": nome, "plano": dict(_plano_padrao(tot, num), contrato=tot)}
            continue
        # várias estimates no mesmo projeto (extras): 30/30/30/10 de cada uma
        d0 = por_id.get(cid)
        fats = (d0 or {}).get("faturas") or []
        nums = [x[1] for x in lista]
        pend, a_fat, contrato = [], 0.0, 0.0
        for nome, num, tot, st, _dt in lista:
            fs = [f for f in fats if _est_da_fatura(f) == num or (num == nums[0] and _est_da_fatura(f) not in nums)]
            pl = _sem_sobra(dict(_casa_plano(_plano_padrao(tot, num), fs), contrato=tot), fs)
            for x in pl.get("pendentes") or []:
                x["estimate"] = num
                x["nome_base"] = x["nome"]
                x["nome"] = "#" + num + " · " + x["nome"]
            pend += pl.get("pendentes") or []
            contrato += tot
        if pend:
            fontes[cid] = {"nome": lista[0][0], "pronto": {"estimate": nums[0], "total": contrato,
                                                         "pendentes": pend, "multi": True}}
    for cid, n in fontes.items():
        d = por_id.get(cid)
        if n.get("pronto"):
            if not d:
                if not n.get("nome"):
                    continue
                d = por.setdefault(n["nome"], {"projeto": n["nome"], "id": cid, "saldo": 0.0,
                                               "faturado": 0.0, "qtd": 0, "vence": None, "faturas": []})
            d["plano"] = n["pronto"]
            continue
        try:
            base = n.get("plano") or _parse_plano(n.get("notes"))
            if base:
                base = {"estimate": base.get("estimate", ""), "total": base.get("total", 0),
                        "parcelas": [{k: v for k, v in x.items() if k not in ("faturada", "fatura")}
                                     for x in base.get("parcelas", [])]}
            plano = _sem_sobra(dict(_casa_plano(base, d["faturas"] if d else []) or {},
                                    contrato=(base or {}).get("total") or 0) if base else None,
                               d["faturas"] if d else [])
        except Exception:
            plano = None
        if not plano or not plano["pendentes"]:
            continue
        if not d:
            if not n.get("nome"):
                continue
            d = por.setdefault(n["nome"],
                               {"projeto": n["nome"], "id": cid,
                                "saldo": 0.0, "faturado": 0.0, "qtd": 0,
                                "vence": None, "faturas": []})
        d["plano"] = {"estimate": plano["estimate"], "total": plano["total"],
                      "pendentes": plano["pendentes"]}
    lista = [d for d in por.values() if d["saldo"] > 0.004 or d.get("plano")]
    lista.sort(key=lambda x: -x["saldo"])
    for d in lista:
        d["saldo"] = round(d["saldo"], 2)
        d["faturado"] = round(d["faturado"], 2)
        d["faturas"].sort(key=lambda f: f.get("data") or "")
    return {"ok": True, "total": round(sum(d["saldo"] for d in lista), 2),
            "projetos": lista}


# ---------------------------------------------------------------- jobnimbus: pipeline
# Contagem de jobs por status, para o modo TV do schedule (?tv=1).
# Só leitura. Fica em cache por 5 minutos para não martelar a API do JobNimbus.
_JN_PIPE = {"t": 0, "dados": None}


def jn_todos_jobs():
    campos = ("jnid,name,display_name,status_name,record_type_name,sales_rep_name,"
              "approved_estimate_total,last_estimate,date_status_change,"
              "is_active,is_archived")
    todos, inicio = [], 0
    for _ in range(40):                                  # teto: 40 mil jobs
        r = requests.get(f"{JN_BASE}/jobs", headers=jn_headers(),
                         params={"size": 1000, "from": inicio, "fields": campos},
                         timeout=60)
        if not r.ok:
            raise HTTPException(502, f"JobNimbus falhou ({r.status_code}).")
        corpo = r.json() or {}
        lote = corpo.get("results") or []
        todos.extend(lote)
        inicio += len(lote)
        if not lote or inicio >= int(corpo.get("count") or 0):
            break
    return todos


@app.get("/jn/pipeline")
def jn_pipeline(authorization: str = Header(default=""), forcar: int = 0):
    """Quantos jobs há em cada status do JobNimbus, com valor e os mais antigos."""
    quem_e(authorization)          # basta estar cadastrado no schedule
    if not forcar and _JN_PIPE["dados"] and time.time() - _JN_PIPE["t"] < 300:
        return _JN_PIPE["dados"]
    agora = time.time()
    por = {}
    total = 0
    for j in jn_todos_jobs():
        if j.get("is_archived") or j.get("is_active") is False:
            continue
        st = (j.get("status_name") or "Sem status").strip()
        d = por.setdefault(st, {"status": st, "count": 0, "valor": 0.0,
                                "parados_30d": 0, "jobs": []})
        valor = float(j.get("approved_estimate_total") or j.get("last_estimate") or 0)
        mudou = j.get("date_status_change") or 0
        dias = int((agora - float(mudou)) / 86400) if mudou else None
        d["count"] += 1
        d["valor"] += valor
        if dias is not None and dias > 30:
            d["parados_30d"] += 1
        d["jobs"].append({"nome": j.get("display_name") or j.get("name") or "",
                          "vendedor": j.get("sales_rep_name") or "",
                          "valor": round(valor, 2), "dias": dias})
        total += 1
    lista = list(por.values())
    for d in lista:
        d["valor"] = round(d["valor"], 2)
        # os 5 parados há mais tempo, que são os que interessam na TV
        d["jobs"].sort(key=lambda x: -(x["dias"] or 0))
        d["jobs"] = d["jobs"][:5]
    lista.sort(key=lambda x: -x["count"])
    dados = {"ok": True, "total": total, "status": lista,
             "atualizado": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())}
    _JN_PIPE.update(t=agora, dados=dados)
    return dados


_JN_EXTRAS = {}


@app.get("/jn/extras")
def jn_extras(ini: str = "", fim: str = "",
              authorization: str = Header(default=""), forcar: int = 0):
    """Jobs do JobNimbus com "Extra" no nome, criados entre ini e fim (YYYY-MM-DD).

    Só lista: o cruzamento com o schedule (PM do card) é feito no app,
    que já tem os cards e a mesma regra de endereço do QuickBooks.
    """
    quem_e(authorization)          # basta estar cadastrado no schedule
    import datetime as _dt
    hoje = _dt.date.today()
    try:
        d_ini = _dt.date.fromisoformat(ini) if ini else hoje - _dt.timedelta(days=92)
        d_fim = _dt.date.fromisoformat(fim) if fim else hoje
    except ValueError:
        raise HTTPException(400, "Datas no formato YYYY-MM-DD.")
    chave = f"{d_ini}|{d_fim}"
    c = _JN_EXTRAS.get(chave)
    if not forcar and c and time.time() - c["t"] < 300:
        return c["dados"]
    t_ini = time.mktime(d_ini.timetuple())
    t_fim = time.mktime((d_fim + _dt.timedelta(days=1)).timetuple())
    campos = ("jnid,name,display_name,number,status_name,record_type_name,"
              "sales_rep_name,date_created,address_line1,city,state_text,zip,"
              "approved_estimate_total,last_estimate,is_active,is_archived")
    todos, inicio = [], 0
    for _ in range(40):
        r = requests.get(f"{JN_BASE}/jobs", headers=jn_headers(),
                         params={"size": 1000, "from": inicio, "fields": campos},
                         timeout=60)
        if not r.ok:
            raise HTTPException(502, f"JobNimbus falhou ({r.status_code}).")
        corpo = r.json() or {}
        lote = corpo.get("results") or []
        todos.extend(lote)
        inicio += len(lote)
        if not lote or inicio >= int(corpo.get("count") or 0):
            break
    eh_extra = _re.compile(r"\bextras?\b", _re.I)
    lista = []
    for j in todos:
        nome = str(j.get("name") or "")
        disp = str(j.get("display_name") or "")
        if not (eh_extra.search(nome) or eh_extra.search(disp)):
            continue
        criado = float(j.get("date_created") or 0)
        if not (t_ini <= criado < t_fim):
            continue
        lista.append({
            "jnid": j.get("jnid") or "",
            "numero": j.get("number") or "",
            "nome": nome or disp,
            "contato": disp,
            "tipo": j.get("record_type_name") or "",
            "status": j.get("status_name") or "",
            "vendedor": j.get("sales_rep_name") or "",
            "criado": time.strftime("%Y-%m-%d", time.localtime(criado)) if criado else "",
            "endereco": ", ".join(x for x in [str(j.get("address_line1") or "").strip(),
                                             str(j.get("city") or "").strip(),
                                             str(j.get("state_text") or "").strip()] if x),
            "valor": round(float(j.get("approved_estimate_total") or 0), 2),
            "estimate": round(float(j.get("last_estimate") or 0), 2),
            "arquivado": bool(j.get("is_archived")),
        })
    lista.sort(key=lambda x: x["criado"])
    dados = {"ok": True, "ini": str(d_ini), "fim": str(d_fim),
             "total_jn": len(todos), "extras": lista}
    _JN_EXTRAS[chave] = {"t": time.time(), "dados": dados}
    return dados


@app.get("/jn/plano/debug")
def jn_plano_debug(num: str, authorization: str = Header(default="")):
    """Lê de novo (sem cache) as condições de pagamento de uma estimate."""
    quem_e(authorization)
    _JN_PLANO.pop(str(num), None)
    out = {"ok": True, "num": num}
    try:
        est = find_estimate(num)
        out["estimate_campos"] = sorted(est.keys())
        out["related"] = est.get("related")
        out["tem_pdf"] = bool(est.get("attachment_id"))
    except HTTPException as e:
        out["erro_estimate"] = e.detail
    out["texto"] = jn_condicoes_pagamento(num)
    out["diag"] = _JN_DIAG.get(str(num), "")
    out["plano"] = _parse_plano(out["texto"])
    try:
        out["pdftotext"] = subprocess.run(["pdftotext", "-v"], capture_output=True,
                                          timeout=10).stderr.decode()[:80]
    except Exception as e:
        out["pdftotext"] = "não instalado: " + str(e)[:100]
    return out


@app.get("/qb/plano/debug")
def qb_plano_debug(qbid: str, num: str = "", authorization: str = Header(default="")):
    """Mostra de onde o plano de pagamento de um projeto está (ou não) vindo."""
    quem_e(authorization)
    c = qb_cliente_inteiro(qbid)
    try:
        cq = qb_query("select * from Customer where Id = '" + _esc_sql(qbid) + "'"
                      ).get("Customer") or []
    except HTTPException as e:
        cq = [{"erro": str(e.detail)}]
    ests = qb_estimates_projeto(qbid)
    fat = qb_faturas(qbid)
    return {"ok": True,
            "leitura_direta": {"nome": c.get("FullyQualifiedName"), "Job": c.get("Job"),
                               "IsProject": c.get("IsProject"), "Notes": c.get("Notes"),
                               "ParentRef": c.get("ParentRef")},
            "consulta_select": [{"Notes": x.get("Notes"), "erro": x.get("erro")} for x in cq],
            "estimates": [{"num": e.get("DocNumber"), "total": e.get("TotalAmt"),
                           "status": e.get("TxnStatus"), "memo": e.get("PrivateNote"),
                           "msg": (e.get("CustomerMemo") or {}).get("value")} for e in ests],
            "gql": {"notes": qb_notes_projeto_gql(c.get("FullyQualifiedName") or "", qbid),
                    "projetos_lidos": len(_GQL_PROJ.get("dados") or {}),
                    "erro": _GQL_PROJ.get("erro", "")},
            "plano": qb_plano_projeto(qbid, num, fat["faturas"])}


class ProjReq(BaseModel):
    plano: str = ""           # plano de pagamento colado no card (manda em tudo)
    com_plano: bool = False   # só o card aberto pede o plano (a varredura de margens não)
    planos: dict = {}         # plano editado no card, por número de estimate
    num: str = ""
    rua: str = ""
    cidade: str = ""
    qbid: str = ""


# ---------------------------------------------------------------- plano de pagamento
# Desde dez/2026 as invoices de middle/final NÃO são criadas na venda: o plano
# fica na Notes do projeto no QuickBooks, por exemplo
#     30% Down Payment - $14,850.00
#     30% 1st Middle Payment - $14,850.00
#     10% Final Payment - $4,950.00
#     Total - $49,500.00
# e cada invoice é criada quando chega a hora. Aqui o texto vira parcelas, e
# cada parcela é ligada à invoice que já existe (pelo nome ou pelo valor).
import re as _re_pl

_PL_NUM = r"([\d,]+(?:\.\d{1,2})?)"


def _num_pl(t):
    try:
        return float(str(t).replace(",", ""))
    except (TypeError, ValueError):
        return 0.0


def _chave_parcela(nome):
    k = _re_pl.sub(r"\bpayments?\b", "", nome or "", flags=_re_pl.I)
    k = _re_pl.sub(r"[^A-Za-z0-9]+", "-", k).strip("-").upper()
    return k or "PARCELA"


def _parse_plano(txt):
    t = str(txt or "")
    if "%" not in t:
        return None
    t2 = _re_pl.sub(r"\s+(?:and|&|\+)\s+|;", ", ", t, flags=_re_pl.I)
    est = _re_pl.search(r"#\s*(\d{3,})", t)
    tot = _re_pl.search(r"total\s*[-–:]?\s*\$?\s*" + _PL_NUM, t, _re_pl.I)
    total = _num_pl(tot.group(1)) if tot else 0.0
    por = {}
    # % com vírgula ou ponto decimal ("24,04%" ou "24.04%")
    padrao = (r"(\d+(?:[.,]\d+)?)\s*%\s*(?:of\s+)?([^,\n\r$%]+?)\s*"
              r"(?:[-–:]\s*\$\s*" + _PL_NUM + r")?\s*(?=,|\n|\r|$)")
    for m in _re_pl.finditer(padrao, t2):
        pct = _num_pl(m.group(1).replace(",", "."))
        nome = m.group(2).strip(" -–:\t")
        if not nome or pct <= 0 or pct > 100 or nome.lower().startswith("total"):
            continue
        k = _chave_parcela(nome)
        valor = _num_pl(m.group(3)) if m.group(3) else 0.0
        velho = por.get(k)
        if velho and (velho["valor"] or not valor):
            continue                      # o resumo da 1ª linha repete sem valor
        por[k] = {"chave": k, "num": "PLAN-" + k, "nome": nome,
                  "pct": pct, "valor": valor, "ordem": velho["ordem"] if velho else len(por)}
    if not por:
        return None
    parcelas = sorted(por.values(), key=lambda x: x["ordem"])
    if not total:
        soma = sum(p["valor"] for p in parcelas)
        spct = sum(p["pct"] for p in parcelas)
        if soma and all(p["valor"] for p in parcelas) and abs(spct - 100) < 0.5:
            total = soma
    for p in parcelas:
        if not p["valor"] and total:
            p["valor"] = round(total * p["pct"] / 100.0, 2)
        p.pop("ordem", None)
    return {"estimate": est.group(1) if est else "", "total": round(total, 2),
            "parcelas": parcelas}


def _numera(plano):
    """Chave de cada parcela com o número da estimate: um card pode ter várias
    estimates, e "PLAN-FINAL" de uma não pode pegar a data da outra."""
    if plano:
        est = str(plano.get("estimate") or "").strip()
        for p in plano.get("parcelas") or []:
            p["num"] = "PLAN-" + (est + "-" if est else "") + p["chave"]
    return plano


def _casa_plano(plano, faturas):
    """Marca as parcelas que já têm invoice. 1º pelo nome, 2º pelo valor."""
    if not plano:
        return None
    _numera(plano)
    usadas = set()
    fats = [f for f in (faturas or [])
            if not (abs(float(f.get("valor") or 0)) < 0.005
                    and "void" in str(f.get("memo") or "").lower())]
    parc = [dict(p, faturada=False, fatura="") for p in plano["parcelas"]]

    def rot(f):
        return " ".join(_re_pl.sub(r"[^a-z0-9]+", " ",
                                   str(f.get("memo") or "").lower()).split())
    # 1) nome: "1st middle" na nota da invoice (mais específico primeiro)
    for p in sorted(parc, key=lambda x: -len(x["chave"])):
        alvo = p["chave"].lower().replace("-", " ")
        for i, f in enumerate(fats):
            if i in usadas:
                continue
            if _re_pl.search(r"\b" + _re_pl.escape(alvo) + r"\b", rot(f)):
                usadas.add(i); p["faturada"] = True; p["fatura"] = str(f.get("num") or "")
                break
    # 2) valor (faturas antigas com nome diferente). Down só casa com down.
    for p in parc:
        if p["faturada"] or not p["valor"]:
            continue
        eh_down = "down" in p["chave"].lower() or "deposit" in p["chave"].lower()
        for i, f in enumerate(fats):
            if i in usadas:
                continue
            r = rot(f)
            if (("down" in r or "deposit" in r) != eh_down):
                continue
            if abs(float(f.get("valor") or 0) - p["valor"]) <= 1.0:
                usadas.add(i); p["faturada"] = True; p["fatura"] = str(f.get("num") or "")
                break
    pend = [p for p in parc if not p["faturada"]]
    return dict(plano, parcelas=parc, pendentes=pend,
                pendente=round(sum(p["valor"] for p in pend), 2))


# ---- Projects (GraphQL) -------------------------------------------------
# A "Notes" que aparece na tela do projeto novo do QuickBooks NÃO é o campo
# Notes do Customer da API v3 (volta vazio). Ela fica no projeto, que só a API
# de Projects (GraphQL) devolve, e essa API pede o escopo
# project-management.project: reconectar em /qb/connect?projetos=1.
QB_GQL = os.environ.get("QB_GQL_URL", "https://qb.api.intuit.com/graphql")
QB_SCOPE_PROJ = "project-management.project"
_GQL_PROJ = {"t": 0, "dados": None, "erro": ""}

_Q_PROJS = [
    # o nome do campo de texto muda conforme a versão da API: tenta os dois
    """query($after: String) { projectManagementProjects(first: 100, after: $after) {
         edges { node { id name description customer { id } } }
         pageInfo { hasNextPage endCursor } } }""",
    """query($after: String) { projectManagementProjects(first: 100, after: $after) {
         edges { node { id name notes customer { id } } }
         pageInfo { hasNextPage endCursor } } }""",
]


def qb_gql(query, variables=None):
    j = {}
    for tentativa in (1, 2):
        tok, realm = qb_acesso(forcar=(tentativa == 2))
        r = requests.post(QB_GQL, json={"query": query, "variables": variables or {}},
                          headers={"Authorization": "Bearer " + tok,
                                   "Content-Type": "application/json",
                                   "Accept": "application/json"}, timeout=60)
        try:
            j = r.json()
        except ValueError:
            j = {"errors": [{"message": "HTTP %s: %s" % (r.status_code, (r.text or "")[:300])}]}
        if r.status_code == 401 and tentativa == 1:
            continue
        if not r.ok and "errors" not in j:
            j["errors"] = [{"message": "HTTP %s" % r.status_code}]
        return j
    return j


def _nome_chave(n):
    n = str(n or "").split(":")[-1]
    return " ".join(_re_pl.sub(r"[^a-z0-9]+", " ", n.lower()).split())


def qb_notas_projetos_gql():
    """{nome do projeto normalizado: texto da Notes}. Cache de 15 min."""
    # Só com o nível pago da Intuit (Projects API). Ligado por variável no Render.
    if os.environ.get("QB_PROJECTS_API") != "1":
        return {}
    if _GQL_PROJ["dados"] is not None and time.time() - _GQL_PROJ["t"] < 900:
        return _GQL_PROJ["dados"]
    erros = []
    for q in _Q_PROJS:
        out, depois, ok = {}, None, True
        for _ in range(40):
            j = qb_gql(q, {"after": depois})
            if j.get("errors"):
                erros.append("; ".join(str(e.get("message")) for e in j["errors"])[:300])
                ok = False
                break
            con = ((j.get("data") or {}).get("projectManagementProjects") or {})
            for e in con.get("edges") or []:
                n = e.get("node") or {}
                txt = n.get("description") or n.get("notes") or ""
                if txt:
                    out[_nome_chave(n.get("name"))] = txt
                    cid = str((n.get("customer") or {}).get("id") or "")
                    if cid:
                        out["id:" + cid] = txt
            pi = con.get("pageInfo") or {}
            if not pi.get("hasNextPage"):
                break
            depois = pi.get("endCursor")
        if ok:
            _GQL_PROJ.update({"t": time.time(), "dados": out, "erro": ""})
            return out
    _GQL_PROJ.update({"t": time.time(), "dados": {}, "erro": " | ".join(erros)})
    log.warning("Projects GraphQL: %s", _GQL_PROJ["erro"])
    return {}


def qb_notes_projeto_gql(nome, cid=""):
    m = qb_notas_projetos_gql()
    return m.get(_nome_chave(nome)) or m.get("id:" + str(cid)) or ""


def qb_cliente_inteiro(cid):
    """Lê o Customer/projeto pela rota de leitura (traz todos os campos,
    inclusive Notes e ParentRef — a consulta 'select' nem sempre traz)."""
    try:
        return (qb_get("customer/" + str(cid)) or {}).get("Customer") or {}
    except HTTPException:
        try:
            c = qb_query("select * from Customer where Id = '" + _esc_sql(cid) + "'"
                         ).get("Customer") or []
            return c[0] if c else {}
        except HTTPException:
            return {}


def qb_notes_cliente(cid):
    return qb_cliente_inteiro(cid).get("Notes") or ""


def qb_estimates_projeto(cid):
    try:
        return qb_query("select * from Estimate where CustomerRef = '" + _esc_sql(cid)
                        + "' maxresults 50").get("Estimate") or []
    except HTTPException:
        return []


_JN_PLANO = {}        # número da estimate -> (quando, texto das condições)
_JN_DIAG = {}         # número da estimate -> o que aconteceu na última leitura


def _tem_plano(txt):
    return bool(txt) and "%" in txt and bool(_re_pl.search(r"payment|deposit", txt, _re_pl.I))


def jn_nota_pagamento_do_job(est, num):
    ids = [str(r.get("id")) for r in (est.get("related") or [])
           if r.get("type") in ("job", "contact") and r.get("id")]
    if not ids:
        return ""
    notas, diag = [], []
    for jid in ids[:3]:
        lote = []
        for filtro in ({"term": {"primary.id": jid}}, {"term": {"related.id": jid}}):
            flt = json.dumps({"must": [{"term": {"record_type_name": "Note"}}, filtro]})
            try:
                r = requests.get(f"{JN_BASE}/activities", headers=jn_headers(),
                                 params={"filter": flt, "size": 200}, timeout=60)
                if r.ok:
                    corpo = r.json() or {}
                    lote = corpo.get("activity") or corpo.get("results") or []
            except Exception:
                lote = []
            diag.append("%s %s: %s notas" % (list(filtro["term"])[0], jid, len(lote)))
            if lote:
                break
        for a in lote:
            txt = str(a.get("note") or "")
            if _tem_plano(txt):
                notas.append((float(a.get("date_created") or 0), txt))
    _JN_DIAG[str(num)] = "; ".join(diag) + " | com plano: %d" % len(notas)
    if not notas:
        return ""
    num = str(num or "")
    com_num = [n for n in notas if num and _re_pl.search(r"#?\s*" + _re_pl.escape(num) + r"\b", n[1])]
    # nota que cita OUTRA estimate não serve para esta
    sem_num = [n for n in notas if not _re_pl.search(r"#\s*\d{3,}", n[1])]
    if not (com_num or sem_num):
        return ""
    escolha = max(com_num or sem_num, key=lambda n: n[0])
    # só as linhas do plano, para outras porcentagens da nota não atrapalharem
    linhas = [l for l in escolha[1].splitlines() if _tem_plano(l) or _re_pl.search(r"^\s*total", l, _re_pl.I)]
    return "\n".join(linhas) or escolha[1]


def jn_condicoes_pagamento(num):
    """Linhas de condição de pagamento do PDF da estimate no JobNimbus.

    O SumoQuote escreve, por exemplo, "50% DOWN PAYMENT & 50% FINAL PAYMENT"
    ou "30% Down Payment, 30% 1st Middle Payment, ... and 10% Final Payment".
    Só entram linhas com % e a palavra payment/deposit. Guarda por 24 h.
    """
    num = str(num or "").strip()
    if not num:
        return ""
    c = _JN_PLANO.get(num)
    # guarda só 10 s: nota nova ou alterada no JobNimbus aparece logo no card
    # (só o card do projeto consulta o plano, então o volume no JobNimbus é baixo)
    if c and time.time() - c[0] < 10:
        return c[1]
    txt = ""
    try:
        est = find_estimate(num)
        # 1º: a nota interna da estimate no JobNimbus (Internal Notes), onde o
        # financeiro escreve o plano. O nome do campo varia na API, então
        # procura em todo texto da estimate que tenha % e payment.
        notas = []

        def varre(v, chave=""):
            if isinstance(v, dict):
                for k2, v2 in v.items():
                    if k2 not in ("items", "sections", "related", "attachments"):
                        varre(v2, k2)
            elif isinstance(v, str) and "%" in v and _re_pl.search(r"payment|deposit", v, _re_pl.I):
                notas.append(v)
        varre(est)
        if notas:
            _JN_PLANO[num] = (time.time(), "\n".join(notas))
            return _JN_PLANO[num][1]
        # 2º: as notas comuns do job no JobNimbus (Add note). Vale a mais
        # recente com % e payment; se o job tiver mais de uma estimate, a nota
        # que cita o número desta estimate ganha.
        nota = jn_nota_pagamento_do_job(est, num)
        if nota:
            _JN_PLANO[num] = (time.time(), nota)
            return nota
        att = est.get("attachment_id")
        if att:
            import tempfile
            pdf = download_pdf(att)
            with tempfile.TemporaryDirectory() as tmp:
                pth = os.path.join(tmp, "e.pdf")
                with open(pth, "wb") as fh:
                    fh.write(pdf)
                r = subprocess.run(["pdftotext", "-layout", pth, "-"],
                                   capture_output=True, timeout=60)
                bruto = r.stdout.decode("utf-8", "ignore")
            linhas = []
            for ln in bruto.splitlines():
                l2 = " ".join(ln.split())
                if "%" in l2 and _re_pl.search(r"payment|deposit", l2, _re_pl.I):
                    # tira o valor em $ que vem na mesma linha do PDF
                    linhas.append(_re_pl.sub(r"\$\s*[\d,]+(?:\.\d{1,2})?", "", l2).strip())
            txt = "\n".join(linhas[:12])
            _JN_DIAG[num] = (_JN_DIAG.get(num, "") + " | pdf: %d caracteres, %d linhas com %% e payment"
                             % (len(bruto), len(linhas)))
    except Exception as e:                       # nunca derruba o card
        log.warning("Condições da estimate %s no JobNimbus: %s", num, e)
        _JN_DIAG[num] = "erro: " + str(e)[:300]
        txt = ""
    _JN_PLANO[num] = (time.time(), txt)
    return txt


PLANO_PADRAO = [(30, "Down Payment"), (30, "1st Middle Payment"),
                (30, "2nd Middle Payment"), (10, "Final Payment")]


def _plano_padrao(total, est=""):
    if not total:
        return None
    parc = []
    for pct, nome in PLANO_PADRAO:
        k = _chave_parcela(nome)
        parc.append({"chave": k, "num": "PLAN-" + k, "nome": nome, "pct": pct,
                     "valor": round(total * pct / 100.0, 2)})
    return {"estimate": est, "total": round(total, 2), "parcelas": parc}


def _sem_sobra(plano, faturas):
    """Obra já faturada por inteiro (fluxo antigo): nada a criar."""
    if not plano:
        return plano
    fat = sum(float(f.get("valor") or 0) for f in (faturas or []))
    contrato = plano.get("contrato") or plano.get("total") or 0
    if contrato and fat >= contrato - 1:
        plano["pendentes"], plano["pendente"] = [], 0
    return plano


def _est_da_fatura(f):
    m = _re_pl.search(r"estimate\s*#?\s*(\d{3,})", str(f.get("memo") or ""), _re_pl.I)
    return m.group(1) if m else ""


def _est_num_jn(e):
    """O número da estimate no JobNimbus. Às vezes o QuickBooks numera a
    estimate com outro número (ex.: estimate QB #7074 = JobNimbus #6961);
    a nota da estimate ("Estimate 6961, Payment, ...") diz o número certo."""
    m = _re_pl.search(r"estimate\s*#?\s*(\d{3,})", str(e.get("PrivateNote") or e.get("memo") or ""), _re_pl.I)
    if m and m.group(1) != str(e.get("DocNumber") or ""):
        e = dict(e)
        e["DocNumber_qb"] = e.get("DocNumber")
        e["DocNumber"] = m.group(1)
    return e


def qb_plano_projeto(cid, num, faturas, texto_card="", planos_card=None):
    """Plano de pagamento do projeto. Projeto com mais de uma estimate (extras
    lançados no mesmo projeto): um plano por estimate, somados."""
    ests = [_est_num_jn(e) for e in qb_estimates_projeto(cid)
            if str(e.get("TxnStatus") or "").lower() not in ("rejected", "closed")]
    if len(ests) > 1:
        return _plano_varias(cid, ests, num, faturas, texto_card, planos_card or {})
    return _plano_um(cid, num, faturas, texto_card, ests=ests)


def _plano_varias(cid, ests, num, faturas, texto_card, planos):
    ests = sorted(ests, key=lambda e: (str(e.get("TxnDate") or ""), str(e.get("DocNumber") or "")))
    nums = [str(e.get("DocNumber") or "") for e in ests]
    primeira = nums[0]
    partes, resumo = [], []
    for e in ests:
        n = str(e.get("DocNumber") or "")
        # invoice da estimate: pelo número na nota; sem número, é da primeira
        fs = [f for f in (faturas or [])
              if _est_da_fatura(f) == n or (n == primeira and _est_da_fatura(f) not in nums)]
        txt = planos.get(n) or (texto_card if n == str(num or "") else "") or ""
        p = _plano_um(cid, n, fs, txt, ests=[e], so_estimate=True)
        if not p:
            continue
        for x in p.get("parcelas") or []:
            x["estimate"] = n
            x["nome_base"] = x["nome"]
            x["nome"] = "#" + n + " · " + x["nome"]
        partes.append(p)
        resumo.append({"estimate": n, "contrato": p.get("contrato") or 0,
                       "a_faturar": p.get("a_faturar") or 0, "fonte": p.get("fonte") or ""})
    if not partes:
        return None
    fontes = {x["fonte"] for x in resumo}
    return {"multi": True, "estimate": str(num or primeira), "estimates": resumo,
            "total": round(sum(x["contrato"] for x in resumo), 2),
            "contrato": round(sum(x["contrato"] for x in resumo), 2),
            "a_faturar": round(sum(x["a_faturar"] for x in resumo), 2),
            "parcelas": [x for p in partes for x in p.get("parcelas") or []],
            "pendentes": [x for p in partes for x in p.get("pendentes") or []],
            "pendente": round(sum(p.get("pendente") or 0 for p in partes), 2),
            "fonte": fontes.pop() if len(fontes) == 1 else "varias"}


def _plano_um(cid, num, faturas, texto_card="", ests=None, so_estimate=False):
    """Plano de UMA estimate, procurando: plano do card; Notes do projeto;
    memo da estimate; Notes do cliente; JobNimbus; e por fim 30/30/30/10."""
    proj = qb_cliente_inteiro(cid)
    if ests is None:
        ests = [e for e in qb_estimates_projeto(cid)
                if str(e.get("TxnStatus") or "").lower() not in ("rejected", "closed")]
    est = None
    if num:
        est = next((e for e in ests if str(e.get("DocNumber") or "") == str(num)), None)
    if not est and ests:
        est = max(ests, key=lambda e: float(e.get("TotalAmt") or 0))
    nome = proj.get("FullyQualifiedName") or proj.get("DisplayName") or ""
    try:
        nota_gql = qb_notes_projeto_gql(nome, cid)
    except Exception as e:                 # nunca derruba o card
        log.warning("Notes GraphQL %s: %s", cid, e)
        nota_gql = ""
    textos = [("card", texto_card or "")]
    if not so_estimate:            # Notes do projeto/cliente valem para o projeto todo
        textos += [("notes do projeto", nota_gql),
                   ("notes do projeto", proj.get("Notes") or "")]
    if est:
        textos.append(("estimate", str(est.get("PrivateNote") or "")))
        textos.append(("estimate", str((est.get("CustomerMemo") or {}).get("value") or "")))
    pai = (proj.get("ParentRef") or {}).get("value")
    if pai and not so_estimate:
        textos.append(("notes do cliente", qb_notes_cliente(pai)))
    plano, fonte = None, ""
    for f, t in textos:
        plano = _parse_plano(t)
        if plano:
            fonte = f
            break
    total_est = round(float(est.get("TotalAmt") or 0), 2) if est else 0.0
    if not plano and (num or (est or {}).get("DocNumber")):
        # Condições escritas na estimate do JobNimbus (50/50, 40/40/20...)
        plano = _parse_plano(jn_condicoes_pagamento((est or {}).get("DocNumber") or num))
        if plano:
            ok = [x for x in plano["parcelas"]
                  if _re_pl.search(r"down|deposit|middle|final|full|progress|start|complet|install|\d(?:st|nd|rd|th)",
                                   x["nome"], _re_pl.I)
                  and not _re_pl.search(r"fee|credit|card|interest|late|discount", x["nome"], _re_pl.I)]
            # só vale se as parcelas fecham 100%
            if ok and abs(sum(x["pct"] for x in ok) - 100) <= 1:
                plano = {"estimate": plano.get("estimate") or str(num or ""), "total": 0,
                         "parcelas": [dict(x, nome=" ".join(
                             w.capitalize() if w.isalpha() else w.lower()
                             for w in x["nome"].split())) for x in ok]}
                fonte = "jobnimbus"
            else:
                plano = None
    if not plano:
        if not total_est:
            return None
        # A Notes do projeto novo não sai pela API (só no nível pago da Intuit):
        # sem plano escrito, vale a divisão padrão da PLJ sobre a estimate.
        plano = _plano_padrao(total_est, str(est.get("DocNumber") or num or ""))
        fonte = "padrao"
    if not plano.get("total") and total_est:
        plano["total"] = total_est
        for p in plano["parcelas"]:
            if not p["valor"]:
                p["valor"] = round(total_est * p["pct"] / 100.0, 2)
    if not plano.get("estimate"):
        plano["estimate"] = str((est or {}).get("DocNumber") or num or "")
    out = _casa_plano(plano, faturas)
    faturado = sum(float(f.get("valor") or 0) for f in (faturas or []))
    out.update({"fonte": fonte, "contrato": plano.get("total") or total_est,
                "a_faturar": round(max(0.0, (plano.get("total") or total_est) - faturado), 2)})
    if not out["parcelas"]:
        out["motivo"] = ("Não achei o plano (linhas com %) na Notes do projeto "
                         "nem na estimate.")
    return _sem_sobra(out, faturas)


_NOTES_PROJ = {"t": 0, "dados": None}
_PLANO_CARD = {}      # id do projeto -> plano lido quando o card foi aberto
_EST_TODAS = {"t": 0, "dados": None}


def qb_estimates_ativas(meses=18):
    """{id do projeto: (nome, número, total, status)} das estimates recentes."""
    if _EST_TODAS["dados"] is not None and time.time() - _EST_TODAS["t"] < 600:
        return _EST_TODAS["dados"]
    from datetime import timedelta
    corte = (_date.today() - timedelta(days=int(meses * 30.5))).isoformat()
    out, pos = {}, 1
    for _ in range(10):
        lote = qb_query("select * from Estimate where TxnDate >= '" + corte +
                        "' startposition " + str(pos) + " maxresults 1000").get("Estimate") or []
        for e in lote:
            st = str(e.get("TxnStatus") or "").lower()
            if st in ("rejected", "closed"):
                continue
            ref = e.get("CustomerRef") or {}
            cid = str(ref.get("value") or "")
            tot = float(e.get("TotalAmt") or 0)
            if cid and tot:
                out.setdefault(cid, []).append((ref.get("name") or "", str(_est_num_jn(e).get("DocNumber") or ""),
                                                tot, st, str(e.get("TxnDate") or "")))
        if len(lote) < 1000:
            break
        pos += 1000
    _EST_TODAS.update({"t": time.time(), "dados": out})
    return out


def qb_notes_projetos(meses=18):
    """Projetos ativos com plano na Notes. Cache de 10 minutos."""
    if _NOTES_PROJ["dados"] is not None and time.time() - _NOTES_PROJ["t"] < 600:
        return _NOTES_PROJ["dados"]
    from datetime import timedelta
    corte = (_date.today() - timedelta(days=int(meses * 30.5))).isoformat()
    out, pos = {}, 1
    for _ in range(20):
        lote = qb_query("select * from Customer where Active = true startposition "
                        + str(pos) + " maxresults 1000").get("Customer") or []
        for c in lote:
            notas = c.get("Notes") or ""
            if "%" not in notas:
                continue
            criado = str((c.get("MetaData") or {}).get("CreateTime") or "")[:10]
            if criado and criado < corte:
                continue
            out[str(c.get("Id"))] = {"nome": c.get("FullyQualifiedName") or c.get("DisplayName") or "",
                                     "notes": notas}
        if len(lote) < 1000:
            break
        pos += 1000
    _NOTES_PROJ.update({"t": time.time(), "dados": out})
    return out


@app.post("/qb/projeto")
def qb_projeto(req: ProjReq, authorization: str = Header(default="")):
    quem_e(authorization)          # basta estar cadastrado no schedule
    proj = None
    # 1) ligação feita à mão manda em tudo
    if req.qbid:
        nome = ""
        try:
            c = (qb_query("select Id, DisplayName from Customer where Id = '"
                          + _esc_sql(req.qbid) + "'").get("Customer") or [])
            nome = c[0].get("DisplayName", "") if c else ""
        except HTTPException:
            pass
        proj = {"id": req.qbid, "nome": nome or ("Projeto " + req.qbid),
                "via": "manual"}
    # 2) número da estimate (independe do endereço)
    if not proj and req.num:
        for tentativa in (qb_por_memo, qb_por_estimate):
            try:
                proj = tentativa(req.num)
            except HTTPException as e:
                log.warning("Busca por estimate falhou (%s): %s",
                            req.num, e.detail)
            if proj:
                break
    # 3) endereço, como última opção
    if not proj and req.rua:
        try:
            proj = qb_por_endereco(req.rua, req.cidade)
        except HTTPException as e:
            log.warning("Busca por endereço falhou (%s): %s", req.rua, e.detail)
    if not proj:
        return {"ok": False,
                "motivo": ("Projeto não encontrado no QuickBooks. "
                           "Preencha o número da estimate, ou use "
                           "\"Link project\" para escolher na mão.")}

    fat = qb_faturas(proj["id"])
    try:
        # O plano custa mais 2 consultas ao QuickBooks por projeto. A varredura
        # de margens chama esta rota para dezenas de obras de uma vez e, com o
        # plano junto, estourava o limite do QuickBooks e travava o serviço.
        plano = (qb_plano_projeto(proj["id"], req.num, fat["faturas"], req.plano, req.planos)
                 if req.com_plano else None)
        if plano and plano.get("parcelas"):
            _PLANO_CARD[str(proj["id"])] = {"t": time.time(), "plano": plano}
    except Exception as e:                 # plano nunca derruba o card
        log.warning("Plano do projeto %s: %s", proj["id"], e)
        plano = None
    try:
        pl = qb_custos(proj["id"])
    except HTTPException:
        pl = {"receita": fat["faturado"], "custos": 0.0, "lucro": 0.0}

    confere = None
    if req.num:
        marca = "estimate " + str(req.num).strip().lower()
        bate = [f for f in fat["faturas"]
                if marca in (f.get("memo") or "").lower()]
        if bate or (plano and plano.get("estimate") == str(req.num).strip()):
            confere = True
        elif fat["faturas"]:
            confere = False
        # sem nenhuma invoice ainda (faturamento por demanda): não dá para conferir

    try:
        mo = qb_horas_projeto(proj["id"])
    except HTTPException:
        mo = {"horas": 0.0, "custo": 0.0, "pessoas": [], "sem_taxa": []}

    custos = pl["custos"] + mo["custo"]
    lucro = pl["lucro"] - mo["custo"]
    base = pl["receita"] or fat["faturado"]
    pct = round((custos / base) * 100, 1) if base else None
    margem = round((lucro / base) * 100, 1) if base else None
    return {"ok": True, "projeto": proj["nome"], "id": proj["id"],
            "via": proj.get("via"), "outros": proj.get("outros", []),
            "confere_estimate": confere, "plano": plano,
            "faturado": round(fat["faturado"], 2),
            "recebido": round(fat["recebido"], 2),
            "deve": round(fat["saldo"], 2),
            "custos": round(custos, 2),
            "custos_material": round(pl["custos"], 2),
            "mao_obra": round(mo["custo"], 2),
            "horas": mo["horas"], "pessoas": mo["pessoas"],
            "sem_taxa": mo["sem_taxa"],
            "lucro": round(lucro, 2),
            "pct_gasto": pct, "margem": margem,
            # Antes cortava em 12 e sumia fatura de quem tem muitas (ex.: Janet
            # Fogarty, 17 faturas). Agora vão todas, menos as anuladas de $0.
            "faturas": [f for f in fat["faturas"]
                        if not (abs(f["valor"]) < 0.005 and abs(f["saldo"]) < 0.005
                                and "void" in (f.get("memo") or "").lower())]}


# =====================================================================
# PLANILHA DE COBRANÇA (.xlsx) — no formato que a equipe já usa
# =====================================================================
from fastapi.responses import StreamingResponse
from openpyxl import Workbook
from openpyxl.styles import Font, PatternFill, Alignment, Border, Side
from openpyxl.utils import get_column_letter

VERDE = "C6E0B4"
VERM = "FF5B5B"
AMAR = "FFE699"
CINZA = "D9D9D9"
ESCURO = "404040"
BRANCO = "FFFFFF"

COLUNAS = [("Cliente", 30), ("Estimate", 11), ("Down", 12), ("Middle", 12),
           ("Data Middle", 13), ("Situação", 15), ("Final", 12),
           ("Data Final", 13), ("Situação", 15), ("Status", 16),
           ("Total em aberto", 15), ("Observação", 52)]

BORDA = Border(*[Side(style="thin", color="BFBFBF")] * 4)


class LinhaPlan(BaseModel):
    pm: str = ""
    cliente: str = ""
    estimate: str = ""
    down: float = 0
    middle: float = 0
    data_middle: str = ""
    sit_middle: str = ""
    final: float = 0
    data_final: str = ""
    sit_final: str = ""
    status: str = ""
    aberto: float = 0
    obs: str = ""


class PlanReq(BaseModel):
    titulo: str = "Cobranças"
    linhas: list[LinhaPlan] = []


def _cor_situacao(txt):
    t = (txt or "").lower()
    if "pago" in t:
        return VERDE
    if "atras" in t:
        return VERM
    if "prazo" in t:
        return VERDE
    if "sem data" in t:
        return AMAR
    return None


def monta_planilha(req):
    """Monta o arquivo e devolve os bytes. Separado para poder testar."""
    wb = Workbook()
    wb.remove(wb.active)

    por_pm = {}
    for l in req.linhas:
        por_pm.setdefault(l.pm or "Sem PM", []).append(l)

    ordem = sorted(por_pm.keys())
    if len(ordem) > 1:
        ordem = ["TODOS"] + ordem
        por_pm["TODOS"] = list(req.linhas)

    for pm in ordem:
        linhas = por_pm[pm]
        aba = wb.create_sheet((pm or "Sem PM")[:28] or "Sem PM")

        # faixa com o nome do PM
        aba.merge_cells(start_row=1, start_column=1,
                        end_row=1, end_column=len(COLUNAS))
        c = aba.cell(row=1, column=1, value=pm.upper())
        c.font = Font(bold=True, size=13, color=BRANCO)
        c.fill = PatternFill("solid", fgColor=ESCURO)
        c.alignment = Alignment(horizontal="center", vertical="center")
        aba.row_dimensions[1].height = 24

        # cabeçalho
        for i, (nome, larg) in enumerate(COLUNAS, start=1):
            h = aba.cell(row=2, column=i, value=nome)
            h.font = Font(bold=True, size=10)
            h.fill = PatternFill("solid", fgColor=CINZA)
            h.alignment = Alignment(horizontal="center", vertical="center",
                                    wrap_text=True)
            h.border = BORDA
            aba.column_dimensions[get_column_letter(i)].width = larg
        aba.row_dimensions[2].height = 28

        linhas.sort(key=lambda x: ((x.cliente or "").upper(), x.estimate or ""))
        r = 3
        tot_aberto = 0.0
        for l in linhas:
            atrasado = ("atras" in (l.sit_middle or "").lower()
                        or "atras" in (l.sit_final or "").lower())
            valores = [l.cliente, l.estimate, l.down or None, l.middle or None,
                       l.data_middle, l.sit_middle, l.final or None,
                       l.data_final, l.sit_final, l.status,
                       l.aberto or None, l.obs]
            for i, v in enumerate(valores, start=1):
                cel = aba.cell(row=r, column=i, value=v)
                cel.border = BORDA
                cel.font = Font(size=10, bold=(i == 1))
                if i in (3, 4, 7, 11):
                    cel.number_format = '"$"#,##0.00'
                    cel.alignment = Alignment(horizontal="right")
                elif i in (2, 5, 6, 8, 9, 10):
                    cel.alignment = Alignment(horizontal="center")
                else:
                    cel.alignment = Alignment(vertical="center", wrap_text=True)
                if i in (6, 9):
                    cor = _cor_situacao(v)
                    if cor:
                        cel.fill = PatternFill("solid", fgColor=cor)
                        cel.font = Font(size=10, bold=True)
                if i == 10:
                    st = (v or "").lower()
                    if "complet" in st:
                        cel.fill = PatternFill("solid", fgColor=VERDE)
                    elif "hold" in st or "pausad" in st:
                        cel.fill = PatternFill("solid", fgColor=AMAR)
                if i == 12 and atrasado and v:
                    cel.fill = PatternFill("solid", fgColor=VERM)
                    cel.font = Font(size=10, bold=True)
            tot_aberto += float(l.aberto or 0)
            r += 1

        # total
        t = aba.cell(row=r, column=10, value="TOTAL EM ABERTO")
        t.font = Font(bold=True, size=10)
        t.alignment = Alignment(horizontal="right")
        tv = aba.cell(row=r, column=11, value=tot_aberto)
        tv.font = Font(bold=True, size=11)
        tv.number_format = '"$"#,##0.00'
        tv.fill = PatternFill("solid", fgColor=CINZA)
        tv.border = BORDA

        aba.freeze_panes = "A3"
        aba.auto_filter.ref = f"A2:{get_column_letter(len(COLUNAS))}{max(2, r - 1)}"

    buf = io.BytesIO()
    wb.save(buf)
    return buf.getvalue()


@app.post("/planilha")
def planilha(req: PlanReq, authorization: str = Header(default="")):
    quem_e(authorization)
    dados = monta_planilha(req)
    nome = ("cobrancas_" + _re.sub(r"[^A-Za-z0-9]+", "_", req.titulo or "plj")
            + "_" + _date.today().isoformat() + ".xlsx")
    return StreamingResponse(
        io.BytesIO(dados),
        media_type=("application/vnd.openxmlformats-officedocument"
                    ".spreadsheetml.sheet"),
        headers={"Content-Disposition": f'attachment; filename="{nome}"'})


# =====================================================================
# CRIAR E ENVIAR FATURA — o app passa a ESCREVER no QuickBooks.
#
# Até aqui tudo era leitura. Daqui para baixo o serviço cria documento
# contábil de verdade, então cada rota confere o papel de quem chamou:
# viewer não passa. O envio é uma chamada separada de propósito — criar
# e mandar para o cliente são duas decisões diferentes.
#
# O escopo com.intuit.quickbooks.accounting, que já está autorizado,
# cobre escrita. Não precisa reconectar o QuickBooks.
# =====================================================================


def qb_post(caminho, corpo=None, params=None, octeto=False):
    """POST na API. Renova o token e repete uma vez se ele tiver vencido."""
    p = dict(params or {})
    p["minorversion"] = QB_MINOR
    for tentativa in (1, 2):
        tok, realm = qb_acesso(forcar=(tentativa == 2))
        cabec = {"Authorization": "Bearer " + tok, "Accept": "application/json"}
        if octeto:
            # a rota de envio da Intuit exige corpo vazio e este content-type
            cabec["Content-Type"] = "application/octet-stream"
            r = requests.post(f"{QB_API}/{realm}/{caminho}", headers=cabec,
                              params=p, data=b"", timeout=90)
        else:
            cabec["Content-Type"] = "application/json"
            r = requests.post(f"{QB_API}/{realm}/{caminho}", headers=cabec,
                              params=p, json=(corpo or {}), timeout=90)
        tid = r.headers.get("intuit_tid", "")
        if r.ok:
            return r.json()
        log.warning("QBO POST erro %s em %s | intuit_tid=%s | %s",
                    r.status_code, caminho, tid, (r.text or "")[:400])
        if r.status_code == 401 and tentativa == 1:
            continue
        detalhe = (r.text or "")[:300]
        raise HTTPException(502, f"QuickBooks recusou ({r.status_code}) "
                                 f"[intuit_tid {tid or 'n/d'}]: {detalhe}")
    raise HTTPException(502, "QuickBooks não respondeu.")


def _pode_faturar(authorization):
    _, papel, nome = quem_e(authorization)
    if papel not in ("admin", "pm", "finance"):
        raise HTTPException(403, "Só admin, project manager ou financeiro pode faturar.")
    return papel, nome


_rec_cache = {}       # usado aqui e pela seção do recebido, mais abaixo


def _limpa_caches_fatura():
    """A fatura nova precisa aparecer na hora, não daqui a 10 minutos."""
    _inv_cache.update({"quando": 0, "dados": None})
    _rec_cache.clear()


@app.get("/qb/itens")
def qb_itens(authorization: str = Header(default="")):
    """Itens de serviço do QuickBooks — é o que o PM escolhe na linha."""
    quem_e(authorization)
    q = ("select Id, Name, Type, UnitPrice, Description from Item "
         "where Active = true maxresults 500")
    lista = (qb_query(q).get("Item") or [])
    saida = []
    for i in lista:
        if (i.get("Type") or "") == "Category":
            continue
        saida.append({"id": i.get("Id"), "nome": i.get("Name", ""),
                      "tipo": i.get("Type", ""),
                      "descricao": i.get("Description", ""),
                      "preco": float(i.get("UnitPrice") or 0)})
    saida.sort(key=lambda x: (x["nome"] or "").lower())
    return {"ok": True, "itens": saida}


@app.get("/qb/cliente")
def qb_cliente(qbid: str = "", authorization: str = Header(default="")):
    """Nome e e-mail do projeto — para pré-preencher o envio."""
    quem_e(authorization)
    if not qbid:
        raise HTTPException(400, "Sem projeto.")
    c = (qb_query("select * from Customer where Id = '" + _esc_sql(qbid) + "'")
         .get("Customer") or [])
    if not c:
        raise HTTPException(404, "Projeto não encontrado.")
    x = c[0]
    email = ((x.get("PrimaryEmailAddr") or {}).get("Address") or "")
    return {"ok": True, "id": x.get("Id"), "nome": x.get("DisplayName", ""),
            "email": email}


def qb_get_pdf(caminho):
    """Baixa um documento em PDF da API (fatura, orçamento)."""
    p = {"minorversion": QB_MINOR}
    for tentativa in (1, 2):
        tok, realm = qb_acesso(forcar=(tentativa == 2))
        r = requests.get(f"{QB_API}/{realm}/{caminho}",
                         headers={"Authorization": "Bearer " + tok,
                                  "Accept": "application/pdf"},
                         params=p, timeout=90)
        tid = r.headers.get("intuit_tid", "")
        if r.ok and r.content[:4] == b"%PDF":
            return r.content
        log.warning("QBO PDF erro %s em %s | intuit_tid=%s | %s",
                    r.status_code, caminho, tid, (r.text or "")[:300])
        if r.status_code == 401 and tentativa == 1:
            continue
        raise HTTPException(502, f"QuickBooks não devolveu o PDF "
                                 f"({r.status_code}) [intuit_tid {tid or 'n/d'}].")
    raise HTTPException(502, "QuickBooks não respondeu.")


class InvLinha(BaseModel):
    item_id: str = ""
    descricao: str = ""
    valor: float = 0


class InvReq(BaseModel):
    qbid: str = ""            # Id do projeto (Customer) no QuickBooks
    num: str = ""             # número da estimate, vai para o memo
    linhas: list[InvLinha] = []
    vence: str = ""           # YYYY-MM-DD
    memo: str = ""


@app.post("/qb/invoice")
def qb_invoice_criar(req: InvReq, authorization: str = Header(default="")):
    """Cria a fatura. NÃO envia nada para o cliente."""
    papel, quem = _pode_faturar(authorization)
    if not req.qbid:
        raise HTTPException(400, "Sem projeto do QuickBooks.")
    linhas = [l for l in req.linhas if float(l.valor or 0) > 0]
    if not linhas:
        raise HTTPException(400, "A fatura precisa de pelo menos uma linha "
                                 "com valor maior que zero.")

    corpo = {"CustomerRef": {"value": str(req.qbid)}, "Line": []}
    for l in linhas:
        valor = round(float(l.valor), 2)
        det = {"Qty": 1, "UnitPrice": valor}
        if l.item_id:
            det["ItemRef"] = {"value": str(l.item_id)}
        linha = {"Amount": valor, "DetailType": "SalesItemLineDetail",
                 "SalesItemLineDetail": det}
        if l.descricao:
            linha["Description"] = l.descricao
        corpo["Line"].append(linha)

    # Invoice criada por demanda vence no dia em que é criada
    corpo["DueDate"] = req.vence or _date.today().isoformat()

    # mantém a convenção que já existe nas faturas de vocês
    memo = (req.memo or "").strip()
    if req.num and "estimate" not in memo.lower():
        marca = "Estimate #" + str(req.num).strip()
        memo = (marca + (", " + memo if memo else ""))
    if memo:
        corpo["PrivateNote"] = memo

    j = qb_post("invoice", corpo)
    _ABERTAS["t"] = 0          # a lista de abertas tem de mostrar a invoice nova
    inv = j.get("Invoice") or {}
    _limpa_caches_fatura()
    log.info("Fatura %s criada no projeto %s por %s",
             inv.get("DocNumber"), req.qbid, quem or papel)
    return {"ok": True, "id": inv.get("Id"), "num": inv.get("DocNumber"),
            "total": float(inv.get("TotalAmt") or 0),
            "saldo": float(inv.get("Balance") or 0),
            "vence": inv.get("DueDate"), "data": inv.get("TxnDate")}


class EnvioReq(BaseModel):
    invoice_id: str = ""
    email: str = ""


@app.get("/qb/invoice/pdf")
def qb_invoice_pdf(invoice_id: str = "", num: str = "",
                   authorization: str = Header(default="")):
    """Devolve o PDF da fatura.

    Não sobe para o Storage de propósito: o bucket das Work Orders é
    público, e fatura tem valor e dado de cliente. Aqui o arquivo passa
    autenticado e vai direto para o aparelho de quem pediu.
    """
    quem_e(authorization)          # basta estar cadastrado (viewer também)
    if not invoice_id:
        raise HTTPException(400, "Sem a fatura.")
    dados = qb_get_pdf("invoice/" + str(invoice_id).strip() + "/pdf")
    nome = "Invoice_" + (_re.sub(r"[^A-Za-z0-9_-]+", "", str(num or "")) or
                         str(invoice_id)) + ".pdf"
    return StreamingResponse(
        io.BytesIO(dados), media_type="application/pdf",
        headers={"Content-Disposition": f'attachment; filename="{nome}"'})


@app.post("/qb/invoice/enviar")
def qb_invoice_enviar(req: EnvioReq, authorization: str = Header(default="")):
    """Manda a fatura por e-mail pelo próprio QuickBooks."""
    papel, quem = _pode_faturar(authorization)
    if not req.invoice_id:
        raise HTTPException(400, "Sem a fatura.")
    params = {}
    destino = (req.email or "").strip()
    if destino:
        params["sendTo"] = destino
    j = qb_post("invoice/" + str(req.invoice_id).strip() + "/send",
                params=params, octeto=True)
    inv = j.get("Invoice") or {}
    log.info("Fatura %s enviada para %s por %s",
             inv.get("DocNumber"), destino or "e-mail do cadastro",
             quem or papel)
    return {"ok": True, "num": inv.get("DocNumber"),
            "enviado_para": destino or
                            ((inv.get("BillEmail") or {}).get("Address") or ""),
            "status": inv.get("EmailStatus", "")}


# =====================================================================
# RECEBIDO NO PERÍODO — alimenta a tabela de metas por PM
#
# Por que isto é necessário: o /qb/abertas só enxerga fatura EM ABERTO.
# Quando o cliente paga, o projeto some daquela lista — então não dá para
# saber por ali quanto entrou no mês. Os Payment do QuickBooks são o
# registro da baixa, e é isso que esta rota lê.
# =====================================================================

_inv_cache = {}       # Id da fatura -> texto e classificação

# O app já classifica faturas em tipoFatura(): procura "down", "middle",
# "final", "full" no memo. Esta função segue o MESMO vocabulário — se as
# duas divergirem, a tela mostra um tipo e o total soma outro, e ninguém
# consegue conferir nada.
PALAVRAS_DOWN = ("down", "deposit")
PALAVRAS_CONTA = ("middle", "final", "full")


def _texto_fatura(inv):
    """Devolve (memo, texto completo), ambos em minúsculas.

    O memo é onde o app decide o tipo da fatura. O texto completo serve
    de reserva, para quando o memo não disser nada.
    """
    memo = " | ".join(str(x) for x in [
        inv.get("DocNumber") or "",
        inv.get("PrivateNote") or "",
        (inv.get("CustomerMemo") or {}).get("value") or "",
    ] if x).lower()
    resto = []
    for ln in (inv.get("Line") or []):
        resto.append(str(ln.get("Description") or ""))
        det = ln.get("SalesItemLineDetail") or {}
        resto.append(str((det.get("ItemRef") or {}).get("name") or ""))
    inteiro = (memo + " | " + " | ".join(p for p in resto if p)).lower()
    return memo, inteiro


def _classifica(*textos):
    """Entrada não conta para o PM; middle, final e full contam.

    A ORDEM é a mesma do tipoFatura() do app: "down" ganha de
    "middle"/"final". Eu tinha invertido, e o efeito era perverso — uma
    fatura de down payment que citasse "final" em qualquer linha
    aparecia como "Down Payment" na tela e entrava como recebimento no
    total do PM. O rótulo que a pessoa vê e a conta que ela confere
    precisam sair da mesma regra.

    A decisão sai do MEMO quando ele disser algo, porque é o campo que o
    app mostra. As descrições das linhas são só reserva.
    """
    for texto in textos:
        if not texto:
            continue
        if any(p in texto for p in PALAVRAS_DOWN):
            return True
        if any(p in texto for p in PALAVRAS_CONTA):
            return False
    return False


def _corta_padrao(texto):
    """Tira o bloco padrão de formas de pagamento do texto da fatura.

    A mensagem para o cliente traz depois "payment options: ..." (ou o
    antigo "for your convenience..."), que fala em "deposit", "in full"
    etc. e não diz nada sobre o tipo DESTA fatura.
    """
    t = (texto or "").lower().split("payment option")[0]
    return t.split("for your convenience")[0]


def _rotulo_nota(nota):
    """O tipo que o card do app mostra: o 2º pedaço da nota, entre vírgulas.

    A nota vem como "Estimate #4594, Middle Payment, ...". O resto da nota
    pode citar outro tipo ("...after down payment") — foi assim que a
    #4789 da Ellen Seely, Middle no card, saiu como down payment.
    """
    partes = (nota or "").lower().split(",")
    return partes[1].strip() if len(partes) > 1 else ""


def _textos_tipo(inv):
    """Textos da fatura na ordem em que decidem o tipo.

    1º a nota da fatura (PrivateNote) — é o que o card do app mostra
       ("Middle Payment", "Down Payment"...);
    2º a mensagem para o cliente, sem o bloco padrão de pagamento;
    3º as descrições das linhas.
    Antes o recebido juntava nota + mensagem e "down" em qualquer lugar
    ganhava: a #4789 (Ellen Seely) aparecia como Middle no card e saía do
    total do PM como se fosse down payment.
    """
    nota = str(inv.get("PrivateNote") or "").lower()
    msg = _corta_padrao((inv.get("CustomerMemo") or {}).get("value") or "")
    linhas = []
    for ln in (inv.get("Line") or []):
        linhas.append(str(ln.get("Description") or ""))
        det = ln.get("SalesItemLineDetail") or {}
        linhas.append(str((det.get("ItemRef") or {}).get("name") or ""))
    return [_rotulo_nota(nota), nota, msg,
            _corta_padrao(" | ".join(p for p in linhas if p))]


def _eh_full(memo, rotulo=""):
    """Full payment de verdade: "full" na DESCRIÇÃO da fatura.

    O memo do cliente traz depois o bloco padrão "payment options: ..."
    que fala em pagar "in full" — na primeira versão isso marcava quase
    toda fatura como full e derrubou o recebido dos PMs. Agora só vale o
    trecho antes de "payment options".
    """
    rot = _rotulo_nota(rotulo)
    if rot:
        if _re.search(r"full\s*payment|100\s*%[^|]{0,40}payment", rot):
            return True
        if _re.search(r"middle|final|down|deposit", rot):
            return False
    m = (memo or "").lower().split("payment option")[0]
    m = m.split("for your convenience")[0]      # texto padrão antigo
    # Fatura de middle/final que cita "in full" em outra frase não é full
    # payment (ex.: #4668, #4801, #4813 entravam pela metade).
    if _re.search(r"middle|final", m):
        return False
    # "100% Start Date Payment" também é full payment: sem isto a fatura
    # da Theresa Wall (US$ 10.300) entrava inteira para o Herique.
    return bool(_re.search(r"full\s*payment", m)
                or _re.search(r"100\s*%[^|]{0,40}payment", m))


def _eh_entrada(texto):
    """Mantida para quem chama com um texto só."""
    return _classifica(texto, texto)


def qb_faturas_por_id(ids):
    """Busca faturas pelo Id, em lotes, guardando o que já foi lido."""
    # "full" entrou depois: entrada antiga no cache sem essa chave é relida
    faltam = [i for i in ids if i and (i not in _inv_cache
              or (_inv_cache[i].get("fv") != 7
                  and not _inv_cache[i].get("desconhecida")))]
    for k in range(0, len(faltam), 40):
        lote = faltam[k:k + 40]
        lista = "','".join(_esc_sql(str(x)) for x in lote)
        try:
            achadas = qb_query(
                "select * from Invoice where Id in ('" + lista + "')"
            ).get("Invoice") or []
        except Exception:
            achadas = []
        for inv in achadas:
            memo, inteiro = _texto_fatura(inv)
            _inv_cache[str(inv.get("Id"))] = {
                "texto": (memo or inteiro),
                "entrada": _classifica(*_textos_tipo(inv)),
                # Full payment: o app conta metade para o PM quando o
                # pagamento entra depois de a obra começar (extras)
                "full": _eh_full(memo, inv.get("PrivateNote") or ""), "fv": 7,
                "doc": inv.get("DocNumber") or "",
                # Projeto DA FATURA. A baixa às vezes é lançada no cliente
                # principal ("Ellen Seely") e não no projeto ("Ellen
                # Seely:(Rob) Decking - 170 Zoheth..."): sem o endereço o
                # app não acha o card e o dinheiro não ia para o PM.
                "cli": (inv.get("CustomerRef") or {}).get("name") or "",
                "cliid": (inv.get("CustomerRef") or {}).get("value") or "",
            }
        # Fatura que o QuickBooks não devolveu fica marcada como
        # DESCONHECIDA — e desconhecida não é o mesmo que "não é
        # entrada". Antes eu punha entrada=False e o valor entrava no
        # total do PM em silêncio: uma falha de leitura virava dinheiro.
        for x in lote:
            _inv_cache.setdefault(str(x), {"texto": "", "entrada": False,
                                           "doc": "", "desconhecida": True})
    return _inv_cache


def _linhas_do_pagamento(p):
    """Devolve (id_da_fatura, valor) para cada parte do pagamento.

    Um pagamento pode quitar mais de uma fatura de uma vez: nesse caso
    cada parte é classificada por conta própria.
    """
    saida = []
    for ln in (p.get("Line") or []):
        val = float(ln.get("Amount") or 0)
        if val <= 0:
            continue
        alvo = ""
        for lt in (ln.get("LinkedTxn") or []):
            if (lt.get("TxnType") or "") == "Invoice":
                alvo = str(lt.get("TxnId") or "")
                break
        saida.append((alvo, val))
    return saida


def qb_recebido_periodo(ini, fim, detalhado=False):
    """Soma, por projeto, o dinheiro que entrou entre duas datas.

    Só conta middle e final. Entradas (down payment) ficam de fora do
    total do PM, mesmo quando divididas em várias parcelas — a decisão
    é tomada na FATURA, então todas as partes dela caem junto.
    """
    chave = "v8:" + str(ini) + ".." + str(fim)      # v5: full só pela descrição
    guardado = _rec_cache.get(chave)
    if guardado and (time.time() - guardado["quando"]) < 600 and not detalhado:
        return guardado["dados"]

    todos, pos = [], 1
    for _ in range(6):                      # até 6 mil baixas no período
        q = ("select * from Payment "
             "where TxnDate >= '" + _esc_sql(ini) + "' "
             "and TxnDate <= '" + _esc_sql(fim) + "' "
             "startposition " + str(pos) + " maxresults 1000")
        lote = qb_query(q).get("Payment") or []
        todos += lote
        if len(lote) < 1000:
            break
        pos += 1000

    # Uma consulta só para todas as faturas envolvidas, em lotes.
    ids = set()
    for p in todos:
        for fid, _v in _linhas_do_pagamento(p):
            if fid:
                ids.add(fid)
    qb_faturas_por_id(sorted(ids))

    por, linhas = {}, []
    for p in todos:
        ref = p.get("CustomerRef") or {}
        nome = ref.get("name") or ""
        if not nome:
            continue
        def _proj(n, i):
            return por.setdefault(n, {"projeto": n, "id": i or "",
                                      "recebido": 0.0, "qtd": 0,
                                      "entrada": 0.0, "semfatura": 0.0,
                                      "desconhecido": 0.0, "fulls": []})
        d_pag = _proj(nome, ref.get("value"))
        partes = _linhas_do_pagamento(p)
        # Adiantamento sem fatura amarrada: entrou no caixa mas não
        # abateu nada. Nunca contou e continua não contando.
        naoaplicado = float(p.get("UnappliedAmt") or 0)
        if not partes:
            continue
        for fid, val in partes:
            inf = _inv_cache.get(fid) or {}
            # Cada parte vai para o projeto da fatura que ela pagou.
            nproj = inf.get("cli") or nome
            d = _proj(nproj, inf.get("cliid") or ref.get("value")) \
                if nproj != nome else d_pag
            if not fid:
                # parte sem fatura ligada: é adiantamento solto
                d["semfatura"] += val
                classe = "sem fatura"
            elif inf.get("desconhecida"):
                # Não consegui ler a fatura: fica de lado, visível, em
                # vez de entrar calado no total de alguém.
                d["desconhecido"] = d.get("desconhecido", 0.0) + val
                classe = "fatura não lida"
            elif inf.get("entrada"):
                d["entrada"] += val
                classe = "down payment"
            else:
                d["recebido"] += val
                d["qtd"] += 1
                classe = "conta"
            # Cada parte de full payment vai listada com a data: o app
            # compara com o início da obra no schedule e, se já tinha
            # começado, conta só metade para o PM.
            if fid and inf.get("full") and classe in ("conta", "down payment"):
                d["fulls"].append({"data": p.get("TxnDate") or "",
                                   "valor": round(val, 2),
                                   "fatura": inf.get("doc") or fid,
                                   "contou": classe == "conta"})
            if detalhado:
                linhas.append({
                    "projeto": nproj,
                    "data": p.get("TxnDate") or "",
                    "pagamento": p.get("Id") or "",
                    "fatura": inf.get("doc") or fid,
                    "valor": round(val, 2),
                    "classe": classe,
                    "texto": (inf.get("texto") or "")[:160],
                })
        if naoaplicado > 0 and detalhado:
            linhas.append({"projeto": nome, "data": p.get("TxnDate") or "",
                           "pagamento": p.get("Id") or "", "fatura": "",
                           "valor": round(naoaplicado, 2),
                           "classe": "não aplicado", "texto": ""})

    lista = sorted(por.values(), key=lambda x: -x["recebido"])
    for d in lista:
        d["recebido"] = round(d["recebido"], 2)
        d["entrada"] = round(d["entrada"], 2)
        d["semfatura"] = round(d["semfatura"], 2)
        d["desconhecido"] = round(d.get("desconhecido", 0.0), 2)
    lista = [d for d in lista
             if d["recebido"] or d["entrada"] or d["semfatura"]
             or d["desconhecido"]]
    if not detalhado:
        _rec_cache[chave] = {"quando": time.time(), "dados": lista}
    return (lista, linhas) if detalhado else lista


@app.get("/qb/recebido")
def qb_recebido(ini: str = "", fim: str = "",
                authorization: str = Header(default="")):
    """Quanto cada projeto pagou no período. Usado nas metas por PM.

    Sem datas, assume do dia 1º do mês corrente até hoje.
    """
    quem_e(authorization)                   # basta estar cadastrado no schedule
    hoje = _date.today()
    if not ini:
        ini = hoje.replace(day=1).isoformat()
    if not fim:
        fim = hoje.isoformat()
    lista = qb_recebido_periodo(ini, fim)
    return {"ok": True, "ini": ini, "fim": fim,
            "total": round(sum(d["recebido"] for d in lista), 2),
            "entradas": round(sum(d.get("entrada", 0) for d in lista), 2),
            "nao_lidas": round(sum(d.get("desconhecido", 0) for d in lista), 2),
            "fulls_v": 2,
            "projetos": lista}


@app.get("/qb/recebido/cliente")
def qb_recebido_cliente(nome: str = "", ini: str = "", fim: str = "",
                        authorization: str = Header(default="")):
    """Explica, para UM cliente, o que contou e o que não contou.

    Feito para responder à pergunta "por que este down payment entrou no
    total do PM?" sem ter que ler o relatório inteiro. Mostra a fatura,
    o texto em que a decisão se baseou e a classificação.
    """
    quem_e(authorization)
    hoje = _date.today()
    if not ini:
        ini = hoje.replace(day=1).isoformat()
    if not fim:
        fim = hoje.isoformat()
    _lista, linhas = qb_recebido_periodo(ini, fim, detalhado=True)
    alvo = (nome or "").strip().lower()
    if alvo:
        linhas = [l for l in linhas if alvo in (l["projeto"] or "").lower()]
    resumo = {}
    for l in linhas:
        resumo[l["classe"]] = round(resumo.get(l["classe"], 0) + l["valor"], 2)
    return {"ok": True, "cliente": nome, "ini": ini, "fim": fim,
            "palavras_entrada": list(PALAVRAS_DOWN),
            "palavras_que_contam": list(PALAVRAS_CONTA),
            "resumo_por_classe": resumo,
            "linhas": sorted(linhas, key=lambda x: x["data"])}


@app.get("/qb/recebido/detalhe")
def qb_recebido_detalhe(ini: str = "", fim: str = "",
                        authorization: str = Header(default="")):
    """Cada pagamento do período, a fatura que ele quitou e como foi
    classificado.

    Existe para conferir a regra contra o QuickBooks antes de confiar nos
    totais: eu não tenho como ver como as faturas estão escritas, então
    quem valida é quem olha. Se algum 'middle' aparecer como entrada, ou
    o contrário, a coluna 'texto' mostra em cima de qual palavra a
    decisão foi tomada.
    """
    quem_e(authorization)
    hoje = _date.today()
    if not ini:
        ini = hoje.replace(day=1).isoformat()
    if not fim:
        fim = hoje.isoformat()
    lista, linhas = qb_recebido_periodo(ini, fim, detalhado=True)
    resumo = {}
    for l in linhas:
        resumo[l["classe"]] = round(resumo.get(l["classe"], 0) + l["valor"], 2)
    return {"ok": True, "ini": ini, "fim": fim,
            "palavras_entrada": list(PALAVRAS_DOWN),
            "resumo_por_classe": resumo,
            "conta_para_o_pm": round(sum(d["recebido"] for d in lista), 2),
            "linhas": sorted(linhas, key=lambda x: (x["projeto"], x["data"]))}


# =====================================================================
# FINANCEIRO — painel de TV do financeiro (operacao.pljcarpentry.com/?tv=financeiro)
#
# Lê três planilhas do OneDrive pela Microsoft Graph (login Microsoft feito
# uma vez em /ms/connect, igual ao do QuickBooks) e guarda uma "foto" por dia
# na tabela fin_diario do Supabase. As planilhas são sobrescritas todo dia;
# é a foto diária que permite mostrar os dias anteriores.
#
# Variáveis no Render:
#   MS_CLIENT_ID, MS_CLIENT_SECRET   app registrado no Azure (contas pessoais)
#   FIN_LINK_PERFORMANCE             link da planilha da performance (PLJ_Pagamentos)
#   FIN_LINK_RECEBIMENTOS            link da planilha de recebimentos por PM/vendedor
#   FIN_LINK_VENDAS                  link da planilha Controle Faturamento
# Os links NÃO ficam no código: o repositório é público.
# =====================================================================
import unicodedata as _ud
from datetime import datetime as _dt, timedelta as _td
try:
    from zoneinfo import ZoneInfo as _ZI
    _TZ = _ZI("America/New_York")
except Exception:          # pragma: no cover
    _TZ = None

MS_ID = os.environ.get("MS_CLIENT_ID", "")
MS_SECRET = os.environ.get("MS_CLIENT_SECRET", "")
MS_TENANT = os.environ.get("MS_TENANT", "consumers")   # OneDrive pessoal
MS_REDIRECT = SERVICE_URL + "/ms/callback"
MS_ESCOPO = "offline_access Files.Read.All User.Read"
MS_LOGIN = f"https://login.microsoftonline.com/{MS_TENANT}/oauth2/v2.0"
GRAPH = "https://graph.microsoft.com/v1.0"
FIN_LINKS = {
    "performance": os.environ.get("FIN_LINK_PERFORMANCE", ""),
    "recebimentos": os.environ.get("FIN_LINK_RECEBIMENTOS", ""),
    "vendas": os.environ.get("FIN_LINK_VENDAS", ""),
}
_ms_cache = {"access": None, "exp": 0}
_ms_estado = {}
_fin_cache = {"t": 0, "dados": None}
_finqb_cache = {"t": 0, "dados": None}

MESES_PT = ["", "JANEIRO", "FEVEREIRO", "MARCO", "ABRIL", "MAIO", "JUNHO", "JULHO",
            "AGOSTO", "SETEMBRO", "OUTUBRO", "NOVEMBRO", "DEZEMBRO"]
MESES_EN = ["", "JAN", "FEB", "MAR", "APR", "MAY", "JUN", "JUL", "AUG", "SEP",
            "OCT", "NOV", "DEC"]


def _hoje_ny():
    return (_dt.now(_TZ) if _TZ else _dt.utcnow() - _td(hours=4)).date()


def _sem_acento(s):
    s = _ud.normalize("NFKD", str(s or ""))
    return "".join(c for c in s if not _ud.combining(c)).upper().strip()


def so_financeiro(authorization):
    # Liberado para todo usuário cadastrado no schedule (tabela app_users).
    email, papel, nome = quem_e(authorization)
    return email


# ---------------------------------------------------------- login Microsoft
def ms_ler():
    r = requests.get(f"{SUPABASE_URL}/rest/v1/ms_tokens",
                     params={"id": "eq.1", "select": "*"},
                     headers=qb_sb_headers(), timeout=30)
    linhas = r.json() if r.ok else []
    return linhas[0] if linhas else None


def ms_gravar(refresh, conta=""):
    r = requests.post(f"{SUPABASE_URL}/rest/v1/ms_tokens",
                      headers={**qb_sb_headers(), "Prefer": "resolution=merge-duplicates"},
                      json={"id": 1, "refresh_token": refresh, "conta": conta},
                      timeout=30)
    if not r.ok:
        raise HTTPException(500, "Não consegui salvar o login da Microsoft. A tabela "
                                 "ms_tokens existe no Supabase? " + (r.text or "")[:200])


def ms_token(codigo=None, refresh=None):
    dados = {"client_id": MS_ID, "client_secret": MS_SECRET, "scope": MS_ESCOPO}
    if codigo:
        dados.update({"grant_type": "authorization_code", "code": codigo,
                      "redirect_uri": MS_REDIRECT})
    else:
        dados.update({"grant_type": "refresh_token", "refresh_token": refresh})
    r = requests.post(MS_LOGIN + "/token", data=dados, timeout=60)
    if not r.ok:
        corpo = (r.text or "")[:300]
        log.warning("MS token erro %s | %s", r.status_code, corpo)
        if "invalid_grant" in corpo:
            raise HTTPException(428, "O login da Microsoft expirou. Abra /ms/connect de novo.")
        raise HTTPException(502, "Microsoft recusou o login: " + corpo)
    return r.json()


def ms_acesso():
    agora = time.time()
    if _ms_cache["access"] and agora < _ms_cache["exp"]:
        return _ms_cache["access"]
    linha = ms_ler()
    if not linha or not linha.get("refresh_token"):
        raise HTTPException(428, "Microsoft não está conectada. Abra /ms/connect uma vez.")
    j = ms_token(refresh=linha["refresh_token"])
    if j.get("refresh_token") and j["refresh_token"] != linha["refresh_token"]:
        ms_gravar(j["refresh_token"], linha.get("conta", ""))
    _ms_cache.update({"access": j["access_token"],
                      "exp": agora + max(60, int(j.get("expires_in") or 3600) - 300)})
    return _ms_cache["access"]


@app.get("/ms/connect")
def ms_connect():
    if not MS_ID or not SERVICE_URL:
        raise HTTPException(500, "Faltam MS_CLIENT_ID / SERVICE_URL no Render.")
    estado = _secrets.token_urlsafe(24)
    _ms_estado[estado] = time.time()
    for k in [k for k, v in _ms_estado.items() if time.time() - v > 900]:
        _ms_estado.pop(k, None)
    q = requests.utils.quote
    return RedirectResponse(
        MS_LOGIN + "/authorize?client_id=" + MS_ID + "&response_type=code"
        "&redirect_uri=" + q(MS_REDIRECT, safe="") + "&response_mode=query"
        "&scope=" + q(MS_ESCOPO, safe="") + "&state=" + estado + "&prompt=select_account")


@app.get("/ms/callback")
def ms_callback(code: str = "", state: str = "", error_description: str = ""):
    if not code:
        return HTMLResponse("<h3>Autorização cancelada.</h3><p>" +
                            (error_description or "")[:300] + "</p>", status_code=400)
    if not state or state not in _ms_estado:
        return HTMLResponse("<h3>Pedido inválido</h3><p>Comece de novo em "
                            "<a href='/ms/connect'>/ms/connect</a>.</p>", status_code=400)
    _ms_estado.pop(state, None)
    j = ms_token(codigo=code)
    conta = ""
    try:
        me = requests.get(GRAPH + "/me", headers={"Authorization": "Bearer " + j["access_token"]},
                          timeout=30).json()
        conta = me.get("userPrincipalName") or me.get("mail") or ""
    except Exception:
        pass
    ms_gravar(j.get("refresh_token"), conta)
    _ms_cache.update({"access": None, "exp": 0})
    return HTMLResponse("<div style='font-family:system-ui;padding:40px;text-align:center'>"
                        "<h2>Microsoft conectada</h2><p>Conta " + conta +
                        ". Pode fechar esta aba.</p></div>")


@app.get("/ms/status")
def ms_status():
    linha = ms_ler()
    if not linha:
        return {"conectado": False, "motivo": "Rode o financeiro.sql no Supabase e abra /ms/connect."}
    try:
        ms_acesso()
        return {"conectado": True, "conta": linha.get("conta", ""),
                "links": {k: bool(v) for k, v in FIN_LINKS.items()}}
    except HTTPException as e:
        return {"conectado": False, "motivo": e.detail}


# ---------------------------------------------------------- leitura das planilhas
def _share_id(url):
    return "u!" + base64.urlsafe_b64encode(url.encode()).decode().rstrip("=")


def _links_candidatos(url):
    """O OneDrive tem vários formatos de link. A Graph aceita bem o link curto
    (1drv.ms/x/c/...); o link comprido do navegador traz o curto escondido no
    parâmetro redeem= (em base64). Tenta nessa ordem."""
    from urllib.parse import urlparse, parse_qs
    out = []
    try:
        red = (parse_qs(urlparse(url).query).get("redeem") or [""])[0]
        if red:
            out.append(base64.urlsafe_b64decode(red + "=" * (-len(red) % 4)).decode())
    except Exception:
        pass
    out.append(url)
    if "?" in url:
        out.append(url.split("?")[0])
    vistos = []
    for u in out:
        if u and u not in vistos:
            vistos.append(u)
    return vistos


def _erro_curto(r):
    try:
        e = (r.json() or {}).get("error") or {}
        msg = str(e.get("message") or "")
        if "<" in msg:
            msg = ""
        return (str(e.get("code") or "") + (" — " + msg if msg else "")).strip(" —")
    except Exception:
        return (r.text or "")[:120]


def baixa_planilha(url):
    tok = ms_acesso()
    ultimo = ""
    for u in _links_candidatos(url):
        r = requests.get(f"{GRAPH}/shares/{_share_id(u)}/driveItem/content",
                         headers={"Authorization": "Bearer " + tok,
                                  "Prefer": "redeemSharingLink"}, timeout=90)
        if r.ok:
            return r.content
        ultimo = f"{r.status_code} {_erro_curto(r)}"
        log.warning("OneDrive %s para %s", ultimo, u[:60])
    if ultimo.startswith(("401", "403")):
        raise HTTPException(502, "A conta Microsoft conectada não tem acesso a esta planilha "
                                 "(abra o link com essa conta uma vez, ou compartilhe com ela). " + ultimo)
    raise HTTPException(502, "OneDrive não entregou a planilha: " + ultimo)


def _num(v):
    if v is None or v == "":
        return None
    if isinstance(v, (int, float)):
        return float(v)
    t = str(v).replace("$", "").replace(",", "").replace("(", "-").replace(")", "").strip()
    try:
        return float(t)
    except ValueError:
        return None


def _abre(conteudo):
    from openpyxl import load_workbook
    return load_workbook(io.BytesIO(conteudo), data_only=True, read_only=True)


def _aba(wb, *nomes):
    alvo = [_sem_acento(n) for n in nomes]
    for ws in wb.worksheets:
        if _sem_acento(ws.title) in alvo:
            return ws
    for ws in wb.worksheets:
        t = _sem_acento(ws.title)
        if any(a in t for a in alvo):
            return ws
    return None


def le_tabelas_meta(ws):
    """Na aba META_<MÊS>: todas as tabelas com colunas Target / Actual.

    Cada tabela: {titulo, linhas:[{nome,target,actual,falta,pct}], total}.
    O título é o texto da célula à esquerda de "Target" (vazio na primeira).
    """
    linhas = [list(r) for r in ws.iter_rows(min_row=1, max_row=250, max_col=12, values_only=True)]
    tabelas, i = [], 0
    while i < len(linhas):
        r = linhas[i]
        cab = [_sem_acento(c) for c in r]
        # "Target" ou "Target (Down Payment)": basta começar com TARGET
        if any(c.startswith("TARGET") for c in cab) and any(c.startswith("ACTUAL") for c in cab):
            ct = next(k for k, c in enumerate(cab) if c.startswith("TARGET"))
            cn = max(0, ct - 1)
            tab = {"titulo": str(r[cn] or "").strip(), "linhas": [], "total": None}
            j = i + 1
            while j < len(linhas):
                x = linhas[j]
                nome = str(x[cn] or "").strip() if cn < len(x) else ""
                cabx = [_sem_acento(c) for c in x]
                if not nome or (any(c.startswith("TARGET") for c in cabx) and any(c.startswith("ACTUAL") for c in cabx)):
                    break
                lin = {"nome": nome.replace("\n", " "),
                       "target": _num(x[ct] if ct < len(x) else None),
                       "actual": _num(x[ct + 1] if ct + 1 < len(x) else None),
                       "falta": _num(x[ct + 2] if ct + 2 < len(x) else None),
                       "pct": _num(x[ct + 3] if ct + 3 < len(x) else None)}
                if _sem_acento(nome) == "TOTAL":
                    tab["total"] = lin
                    j += 1
                    break
                tab["linhas"].append(lin)
                j += 1
            tabelas.append(tab)
            i = j
        else:
            i += 1
    return tabelas


_MES_ABV_PT = {"JAN": 1, "FEV": 2, "MAR": 3, "ABR": 4, "MAI": 5, "JUN": 6, "JUL": 7,
               "AGO": 8, "SET": 9, "OUT": 10, "NOV": 11, "DEZ": 12}


def _dia_cab(v, ano):
    """Cabeçalho de dia da aba Realizado: data de verdade ou texto '12-out'."""
    if hasattr(v, "year") and hasattr(v, "month"):
        return f"{v.year:04d}-{v.month:02d}-{v.day:02d}"
    m = _re.match(r"^\s*(\d{1,2})\s*[-/ ]\s*([A-Za-zçÇ]{3})", str(v or ""))
    if m and _sem_acento(m.group(2))[:3] in _MES_ABV_PT:
        return f"{ano:04d}-{_MES_ABV_PT[_sem_acento(m.group(2))[:3]]:02d}-{int(m.group(1)):02d}"
    return None


def le_realizado(ws, ano):
    """Aba "Realizado (PM's)": tabelas PM e VEND. com os dias da semana e o Total do mês."""
    linhas = [list(r) for r in ws.iter_rows(min_row=1, max_row=200, max_col=60, values_only=True)]
    tabelas = []
    for i, r in enumerate(linhas):
        cab = [_sem_acento(c) for c in r]
        if "RESPONSAVEL" not in cab:
            continue
        cn = cab.index("RESPONSAVEL")
        ct = cab.index("TOTAL") if "TOTAL" in cab else None
        dias = {k: _dia_cab(v, ano) for k, v in enumerate(r) if k != cn and _dia_cab(v, ano)}
        titulo = ""
        for k in range(i - 1, max(-1, i - 4), -1):
            t = str(linhas[k][cn] or "").strip() if cn < len(linhas[k]) else ""
            if t:
                titulo = t
                break
        tab = {"titulo": titulo, "linhas": []}
        for x in linhas[i + 1:]:
            nome = str(x[cn] or "").strip() if cn < len(x) else ""
            if not nome:
                break
            tab["linhas"].append({"nome": nome,
                                  "total": _num(x[ct]) if ct is not None and ct < len(x) else None,
                                  "dias": {d: _num(x[k]) for k, d in dias.items() if k < len(x) and _num(x[k])}})
        tabelas.append(tab)
    return tabelas


def le_vendas(ws, mes):
    """Na aba 2026 do Controle Faturamento: o bloco do mês (Position | Oct | Goal | Sold...)."""
    abv = MESES_EN[mes]
    linhas = [list(r) for r in ws.iter_rows(min_row=1, max_row=400, max_col=12, values_only=True)]
    for i, r in enumerate(linhas):
        cab = [_sem_acento(c) for c in r]
        if "POSITION" in cab and any(c[:3] == abv for c in cab if c):
            cn = next(k for k, c in enumerate(cab) if c and c[:3] == abv)
            col = {n: (cab.index(n) if n in cab else None)
                   for n in ("GOAL", "SOLD", "TO REACH", "CLOSED CONTRACTS")}
            pega = lambda x, n: _num(x[col[n]]) if col[n] is not None and col[n] < len(x) else None
            out, total = [], None
            for x in linhas[i + 1:]:
                nome = str(x[cn] or "").strip() if cn < len(x) else ""
                # a linha TOTAL costuma ter A e B mescladas: o texto fica na coluna A
                if not nome and cn > 0 and _sem_acento(x[cn - 1]) == "TOTAL":
                    nome = "TOTAL"
                if not nome:
                    break
                lin = {"nome": nome, "meta": pega(x, "GOAL"), "vendido": pega(x, "SOLD"),
                       "falta": pega(x, "TO REACH"), "contratos": pega(x, "CLOSED CONTRACTS")}
                if _sem_acento(nome) == "TOTAL":
                    total = lin
                    break
                out.append(lin)
            return {"linhas": out, "total": total}
    return None


def qb_pl_mes(metodo="Cash"):
    """P&L do mês corrente até hoje, direto do QuickBooks.

    Devolve entrada (Income), custo dos materiais/mão de obra (COGS),
    custo operacional (Expenses) e Net Income.
    """
    hoje = _hoje_ny()
    rel = qb_get("reports/ProfitAndLoss",
                 {"start_date": hoje.replace(day=1).isoformat(),
                  "end_date": hoje.isoformat(),
                  "accounting_method": metodo})
    n = len((rel.get("Columns") or {}).get("Column") or []) or 2
    linhas = (rel.get("Rows") or {}).get("Row") or []

    def total(grupo):
        v = _pl_por_coluna(linhas, grupo, n)
        return round(v[-1], 2) if v else 0.0
    entrada, cogs, desp = total("Income"), total("COGS"), total("Expenses")
    liq_qb = _pl_por_coluna(linhas, "NetIncome", n)
    liq_qb = round(liq_qb[-1], 2) if liq_qb else None
    # Net Income do painel = Entrada - COGS - Custo Operacional, a mesma
    # conta da planilha. O "Net Income" do QuickBooks também desconta
    # Other Income/Other Expenses (ex.: -$175k em outubro), que a planilha
    # não considera — por isso vinha bem diferente.
    # Net Income do painel = Net Operating Income do QuickBooks
    # (Income - COGS - Expenses, sem Other Income/Expenses).
    noi = _pl_por_coluna(linhas, "NetOperatingIncome", n)
    liq = round(noi[-1], 2) if noi else round(entrada - cogs - desp, 2)
    return {"entrada": entrada, "cogs": cogs, "operacional": desp,
            "net": liq, "net_qb": liq_qb,
            "outros": (round(liq_qb - liq, 2) if liq_qb is not None else None),
            "metodo": metodo}


FIN_PL_METODO = os.environ.get("FIN_PL_METODO", "Cash")


def fin_performance_qb(alvo):
    """Troca o "Actual" da tabela de Performance pelo número do QuickBooks.

    A META continua vindo da planilha (muda uma vez por mês). Se a planilha
    não abrir, usa a meta da última foto guardada. O realizado vem sempre
    do QuickBooks, então não depende mais de alguém atualizar a planilha.
    """
    pl = qb_pl_mes(FIN_PL_METODO)
    if not alvo or not alvo.get("linhas"):
        alvo = {"titulo": "", "total": None, "linhas": [
            {"nome": "Entrada", "target": None}, {"nome": "Cost of Goods Sold", "target": None},
            {"nome": "Custo Operacional", "target": None}, {"nome": "Net Income", "target": None}]}
    linhas = []
    for l in alvo["linhas"]:
        n = _sem_acento(l.get("nome"))
        if "ENTRADA" in n or "INCOME" == n or "REVENUE" in n:
            a = pl["entrada"]
        elif "GOODS" in n or "COGS" in n:
            a = pl["cogs"]
        elif "OPERACIONAL" in n or "EXPENSE" in n:
            a = pl["operacional"]
        elif "NET" in n or "LUCRO" in n:
            a = pl["net"]
        else:
            linhas.append(l)
            continue
        t = l.get("target")
        eh_entrada = "ENTRADA" in n or "REVENUE" in n or n == "INCOME"
        linhas.append({"nome": l.get("nome"), "target": t, "actual": a,
                       "falta": (round(t - a, 2) if t is not None else None),
                       "pct": (None if eh_entrada or not pl["entrada"]
                               else round(a / pl["entrada"], 4))})
    return {"titulo": alvo.get("titulo", ""), "total": None, "linhas": linhas,
            "fonte": "QuickBooks", "metodo": pl["metodo"],
            "atualizado": _dt.utcnow().isoformat() + "Z"}


def fin_meta_guardada():
    """Metas da última foto que tem Performance (para quando a planilha falha)."""
    for h in reversed(fin_historico(40)):
        p = (h.get("dados") or {}).get("performance")
        if p and p.get("linhas"):
            return {"titulo": p.get("titulo", ""), "linhas": [
                {"nome": x.get("nome"), "target": x.get("target")} for x in p["linhas"]]}
    return None


def fin_le_planilhas():
    hoje = _hoje_ny()
    erros, saida, baixadas = {}, {}, {}

    def wb_de(chave):
        url = FIN_LINKS.get(chave)
        if not url:
            raise HTTPException(500, f"Falta FIN_LINK_{chave.upper()} no Render.")
        if url not in baixadas:
            baixadas[url] = _abre(baixa_planilha(url))
        return baixadas[url]

    nome_meta = "META_" + MESES_PT[hoje.month]
    for chave in ("performance", "recebimentos"):
        try:
            ws = _aba(wb_de(chave), nome_meta, "META_" + MESES_PT[hoje.month].replace("MARCO", "MARÇO"))
            if ws is None:
                raise HTTPException(404, f"Não achei a aba {nome_meta}.")
            tabs = le_tabelas_meta(ws)
            if chave == "performance":
                saida["performance"] = tabs[0] if tabs else None   # só a META; o realizado vem do QB abaixo
            else:
                pm = next((t for t in tabs if "PROJECT" in _sem_acento(t["titulo"])
                           or _sem_acento(t["titulo"]) == "PM"), None)
                outras = [t for t in tabs[1:] if t is not pm]
                rec = {"pm": pm, "vendedores": outras[0] if outras else None, "aba": ws.title}
                # A aba "Realizado (PM's)" traz o dia a dia da semana de cada PM e vendedor.
                wr = _aba(wb_de(chave), "REALIZADO (PM'S)", "REALIZADO")
                if wr is not None:
                    rz = le_realizado(wr, hoje.year)
                    rec["realizado"] = rz
                    if not rec["vendedores"]:
                        vt = next((t for t in rz if _sem_acento(t["titulo"]).startswith("VEND")), None)
                        if vt:
                            rec["vendedores"] = {"titulo": "Vendedores", "fonte": "Realizado",
                                                 "linhas": [{"nome": l["nome"], "actual": l["total"],
                                                             "target": None, "falta": None, "pct": None}
                                                            for l in vt["linhas"]], "total": None}
                saida["recebimentos"] = rec
        except HTTPException as e:
            erros[chave] = str(e.detail)
        except Exception as e:
            log.exception("financeiro %s", chave)
            erros[chave] = "Erro lendo a planilha: " + str(e)[:200]
    # Performance: realizado do QuickBooks, meta da planilha (ou da última foto)
    try:
        meta = saida.get("performance") or fin_meta_guardada()
        saida["performance"] = fin_performance_qb(meta)
        erros.pop("performance", None)
    except HTTPException as e:
        erros["performance"] = "QuickBooks: " + str(e.detail)
    except Exception as e:
        log.exception("financeiro performance qb")
        erros["performance"] = "QuickBooks: " + str(e)[:200]
    try:
        ws = _aba(wb_de("vendas"), str(hoje.year))
        if ws is None:
            raise HTTPException(404, f"Não achei a aba {hoje.year}.")
        saida["vendas"] = le_vendas(ws, hoje.month)
    except HTTPException as e:
        erros["vendas"] = str(e.detail)
    except Exception as e:
        log.exception("financeiro vendas")
        erros["vendas"] = "Erro lendo a planilha: " + str(e)[:200]
    return saida, erros


def fin_grava_dia(dados):
    dia = _hoje_ny().isoformat()
    try:
        requests.post(f"{SUPABASE_URL}/rest/v1/fin_diario",
                      headers={**qb_sb_headers(), "Prefer": "resolution=merge-duplicates"},
                      json={"dia": dia, "dados": dados, "atualizado": _dt.utcnow().isoformat() + "Z"},
                      timeout=30)
    except Exception as e:
        log.warning("fin_diario: %s", e)


def fin_historico(dias=45):
    desde = (_hoje_ny() - _td(days=dias)).isoformat()
    r = requests.get(f"{SUPABASE_URL}/rest/v1/fin_diario",
                     params={"dia": f"gte.{desde}", "select": "dia,dados,atualizado",
                             "order": "dia.asc"},
                     headers=qb_sb_headers(), timeout=30)
    return r.json() if r.ok else []


@app.get("/fin/planilhas")
def fin_planilhas(authorization: str = Header(default=""), forcar: int = 0):
    """Planilhas de hoje + as fotos dos dias anteriores."""
    so_financeiro(authorization)
    agora = time.time()
    if forcar or not _fin_cache["dados"] or agora - _fin_cache["t"] > 300:
        dados, erros = fin_le_planilhas()
        if dados:
            # junta com a foto de hoje já gravada, para uma planilha que falhou
            # agora não apagar o que estava certo mais cedo
            hist = {h["dia"]: h["dados"] for h in fin_historico(1)}
            antes = hist.get(_hoje_ny().isoformat()) or {}
            fin_grava_dia({**antes, **dados})
        _fin_cache.update({"t": agora, "dados": {"erros": erros}})
    return {"ok": True, "hoje": _hoje_ny().isoformat(), "erros": _fin_cache["dados"]["erros"],
            "historico": fin_historico()}


class PrevReq(BaseModel):
    dia: str
    rec: dict


@app.post("/fin/previsao")
def fin_previsao(req: PrevReq, authorization: str = Header(default="")):
    """Guarda a previsão de recebimentos do dia (a das 8h) na foto do dia.

    A previsão é montada pelo painel (cards do schedule + QuickBooks). Só grava
    uma vez por dia, a partir das 8h de Cape Cod; as próximas chamadas do mesmo
    dia não mudam o que ficou gravado."""
    so_financeiro(authorization)
    hoje = _hoje_ny().isoformat()
    if req.dia != hoje:
        return {"ok": False, "motivo": "só grava o dia de hoje (" + hoje + ")"}
    agora = _dt.now(_TZ) if _TZ else _dt.utcnow() - _td(hours=4)
    if agora.hour < 8:
        return {"ok": False, "motivo": "antes das 8h"}
    hist = {h["dia"]: h["dados"] for h in fin_historico(1)}
    antes = hist.get(hoje) or {}
    if antes.get("previsao_rec"):
        return {"ok": True, "ja_tinha": True, "previsao_rec": antes["previsao_rec"]}
    rec = dict(req.rec or {})
    rec["hora"] = agora.strftime("%H:%M")
    fin_grava_dia({**antes, "previsao_rec": rec})
    return {"ok": True, "gravou": True, "previsao_rec": rec}


_finpago_cache = {}


@app.get("/fin/pago")
def fin_pago(ini: str = "", fim: str = "", authorization: str = Header(default="")):
    """O que saiu das contas de banco no QuickBooks, dia a dia, entre ini e fim:
    despesas e cheques (Purchase, menos cartão de crédito) e pagamentos de
    contas (BillPayment por cheque/banco)."""
    so_financeiro(authorization)
    if not (_re_pl.match(r"^\d{4}-\d{2}-\d{2}$", ini) and _re_pl.match(r"^\d{4}-\d{2}-\d{2}$", fim)):
        raise HTTPException(400, "ini e fim no formato AAAA-MM-DD")
    ch = ini + ".." + fim
    c = _finpago_cache.get(ch)
    if c and time.time() - c["t"] < 300:
        return c["dados"]
    dias, erros = {}, {}

    def poe(dia, t, nome, v, conta=""):
        if not dia or not v:
            return
        d = dias.setdefault(dia, {"total": 0.0, "itens": []})
        d["total"] = round(d["total"] + v, 2)
        d["itens"].append({"t": t, "nome": nome or "(sem nome)", "v": round(v, 2), "conta": conta})

    def todos(ent):
        out, pos = [], 1
        for _ in range(10):
            lote = qb_query(f"select * from {ent} where TxnDate >= '{ini}' and TxnDate <= '{fim}' "
                            f"startposition {pos} maxresults 1000").get(ent) or []
            out += lote
            if len(lote) < 1000:
                break
            pos += 1000
        return out

    try:
        for x in todos("Purchase"):
            if str(x.get("PaymentType") or "") == "CreditCard" or x.get("Credit") is True:
                continue
            poe(x.get("TxnDate"), "despesa", (x.get("EntityRef") or {}).get("name", ""),
                float(x.get("TotalAmt") or 0), (x.get("AccountRef") or {}).get("name", ""))
    except HTTPException as e:
        erros["despesas"] = str(e.detail)
    try:
        for x in todos("BillPayment"):
            if str(x.get("PayType") or "") == "CreditCard":
                continue
            conta = ((x.get("CheckPayment") or {}).get("BankAccountRef") or {}).get("name", "")
            poe(x.get("TxnDate"), "contas", (x.get("VendorRef") or {}).get("name", ""),
                float(x.get("TotalAmt") or 0), conta)
    except HTTPException as e:
        erros["contas"] = str(e.detail)
    for d in dias.values():
        d["itens"].sort(key=lambda i: -i["v"])
    out = {"ok": True, "ini": ini, "fim": fim, "dias": dias, "erros": erros}
    _finpago_cache[ch] = {"t": time.time(), "dados": out}
    return out


@app.get("/fin/pl")
def fin_pl(authorization: str = Header(default="")):
    """Para conferir: P&L do mês pelo regime de caixa e de competência."""
    so_financeiro(authorization)
    return {"ok": True, "cash": qb_pl_mes("Cash"), "accrual": qb_pl_mes("Accrual"),
            "usado": FIN_PL_METODO}


@app.get("/fin/pl/receita")
def fin_pl_receita(ini: str = "", fim: str = "", authorization: str = Header(default="")):
    """Para conferir a Entrada da Performance: cada lançamento das contas de
    receita (regime de caixa), com tipo, data, cliente e valor.

    Separa o que veio de pagamento de fatura do resto (sales receipt,
    depósito direto, journal entry...), que é o que a planilha não enxerga.
    """
    so_financeiro(authorization)
    hoje = _hoje_ny()
    ini = ini or hoje.replace(day=1).isoformat()
    fim = fim or hoje.isoformat()
    rel = qb_get("reports/ProfitAndLossDetail",
                 {"start_date": ini, "end_date": fim, "accounting_method": "Cash",
                  "columns": "tx_date,txn_type,doc_num,name,memo,account_name,subt_nat_amount"})
    cols = [c.get("ColTitle") or c.get("ColType") or "" for c in
            ((rel.get("Columns") or {}).get("Column") or [])]
    linhas = []

    def varre(rows, secao):
        for r in (rows or []):
            titulo = ((r.get("Header") or {}).get("ColData") or [{}])[0].get("value") or ""
            grupo = r.get("group") or ""
            sec = secao or (grupo if grupo in ("Income", "COGS", "Expenses",
                                               "OtherIncome", "OtherExpenses") else "")
            if r.get("type") == "Data" or (r.get("ColData") and not r.get("Rows")):
                vals = [c.get("value") or "" for c in (r.get("ColData") or [])]
                d = dict(zip(cols, vals))
                d["_secao"] = secao
                linhas.append(d)
            filhos = (r.get("Rows") or {}).get("Row")
            if filhos:
                varre(filhos, sec or (titulo if grupo == "" else ""))
    varre((rel.get("Rows") or {}).get("Row") or [], "")

    def num(v):
        try:
            return float(str(v).replace(",", ""))
        except ValueError:
            return 0.0
    receita = [l for l in linhas if l.get("_secao") == "Income"]
    vk = next((c for c in cols if "amount" in c.lower()), cols[-1] if cols else "")
    tk = next((c for c in cols if "type" in c.lower()), "")
    por_tipo = {}
    for l in receita:
        t = l.get(tk) or "?"
        por_tipo[t] = round(por_tipo.get(t, 0.0) + num(l.get(vk)), 2)
    fora = [l for l in receita if (l.get(tk) or "") not in ("Invoice", "Payment")]
    return {"ok": True, "ini": ini, "fim": fim, "colunas": cols,
            "total": round(sum(num(l.get(vk)) for l in receita), 2),
            "por_tipo": por_tipo, "fora_de_fatura": fora, "qtd": len(receita)}


# ---------------------------------------------------------- QuickBooks: contas a pagar e saldo
@app.get("/fin/qb")
def fin_qb(authorization: str = Header(default=""), forcar: int = 0):
    so_financeiro(authorization)
    agora = time.time()
    if not forcar and _finqb_cache["dados"] and agora - _finqb_cache["t"] < 300:
        return _finqb_cache["dados"]
    contas, pagar, erros = [], [], {}
    try:
        for a in (qb_query("select Id, Name, AccountType, CurrentBalance, Active from Account "
                           "where AccountType = 'Bank' maxresults 200").get("Account") or []):
            if a.get("Active") is False:
                continue
            contas.append({"nome": a.get("Name"), "saldo": round(float(a.get("CurrentBalance") or 0), 2)})
    except HTTPException as e:
        erros["saldo"] = str(e.detail)
    try:
        pos = 1
        for _ in range(5):
            lote = qb_query("select Id, DocNumber, VendorRef, TxnDate, DueDate, Balance from Bill "
                            f"where Balance > '0' startposition {pos} maxresults 1000").get("Bill") or []
            for b in lote:
                pagar.append({"fornecedor": (b.get("VendorRef") or {}).get("name", ""),
                              "num": b.get("DocNumber") or "", "data": b.get("TxnDate"),
                              "vence": b.get("DueDate") or b.get("TxnDate"),
                              "saldo": round(float(b.get("Balance") or 0), 2)})
            if len(lote) < 1000:
                break
            pos += 1000
    except HTTPException as e:
        erros["pagar"] = str(e.detail)
    out = {"ok": True, "contas": contas, "saldo": round(sum(c["saldo"] for c in contas), 2),
           "pagar": pagar, "erros": erros}
    _finqb_cache.update({"t": agora, "dados": out})
    return out
