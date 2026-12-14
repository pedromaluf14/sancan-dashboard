"""Busca os dados da Sancan no Windsor.ai e grava em metrics.json.

Duas telas no painel:
  * Nova Caucaia: Meta Ads das campanhas de leads do loteamento (nome da campanha contém
    "Nova Caucaia"), no padrão Rede Lopes. Item do painel = conjunto de anúncios.
  * Sancan · Perfil: crescimento do Instagram @sancanempreendimentos (seguidores, visualizações,
    interações, posts) + as campanhas de perfil da conta (todas as que NÃO são de Nova Caucaia:
    engajamento/seguidores e ThruPlay de Reels).

Roda no GitHub Actions (ver .github/workflows/atualizar-dados.yml), de hora em hora.
A chave da API vem do secret WINDSOR_API_KEY — nunca coloque a chave no código.

Formato de saída (lido pelo index.html):
{
  "updatedAt", "today",
  "account": {"name", "spendCap", "amountSpent", "balance", "spend7"},   # conta inteira, em reais
  # ---- Nova Caucaia (só campanhas de Nova Caucaia) ----
  "daily": {"<conjunto>": {"AAAA-MM-DD": [spend, impr, clicks, leads]}},
  "reach": {"last7"|"prev7"|"month": {"account": n, "campaigns": {"<conjunto>": n}}},
  "breakdown": {"last7"|"month": {"gender", "age", "platform", "device"}},
  "budgets": {"<conjunto>": {"type": "ABO"|"CBO", "daily": reais, "campaign": "..."}},
  "topAds": [...], "adsByCampaign": {"last7"|"month": {"<conjunto>": [...]}},
  # ---- Sancan · Perfil ----
  "profile": {
    "username", "followers", "media",
    "followersHistory": {"AAAA-MM-DD": n},            # foto do total de seguidores a cada dia (acumula)
    "daily": {"AAAA-MM-DD": [views, reach, newFollowers, interactions, engaged, viewsNonFollowers]},
    "ads": {"<campanha>": {"AAAA-MM-DD": [spend, impr, profileVisits, thruplays, engagement, videoPlays]}},
    "campaigns": {"<campanha>": {"status", "objective", "budget"}},
    "topAds": {"last7"|"month": [{"campaign","name","visits","thruplays","spend","link","ig","thumb"}]},
    "posts": [{"date","type","caption","link","thumb","views","reach","interactions","saves","shares","follows"}]
  }
}
"""
import glob
import hashlib
import json
import os
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from collections import defaultdict
from datetime import datetime, timedelta, timezone

ACCOUNT_ID = "1194212551169143"     # Grupo Sancan (Oficial) — Meta Ads
IG_ACCOUNT = "17841456237486517"    # @sancanempreendimentos — Instagram
NC_MATCH = "nova caucaia"           # campanha com este texto no nome = tela Nova Caucaia
GROUP = "adset_name"                # item da tela Nova Caucaia = conjunto de anúncios
# Lead = "Leads (formulário)" do Gerenciador de Anúncios. NÃO usar actions_lead.
LEAD_FIELD = "actions_onsite_conversion_lead_grouped"
START_DATE = "2026-01-01"
IG_DAYS = 90                        # janela de dados diários do Instagram buscada a cada hora
TOP_ADS = 6
TOP_ADS_PER_CAMPAIGN = 6
TOP_POSTS = 12
TZ = timezone(timedelta(hours=-3))  # America/Sao_Paulo
ROOT = os.path.join(os.path.dirname(os.path.abspath(__file__)), "..")
OUT = os.path.join(ROOT, "metrics.json")
ADS_DIR = os.path.join(ROOT, "assets", "ads")


# --- Retentativa automática: o Windsor.ai às vezes fica lento ou fora do ar por alguns minutos.
# Em vez de falhar na primeira, tenta de novo (até 4 vezes, esperando 30s, 60s e 120s).
# Erros de configuração (chave inválida, campo errado = HTTP 4xx) falham na hora, sem insistir.
_WINDSOR_TENTATIVAS = 4
_WINDSOR_TIMEOUT = 180            # segundos por tentativa
_WINDSOR_ESPERAS = [30, 60, 120]  # pausa entre as tentativas
_WINDSOR_ORCAMENTO = 20 * 60      # no máximo 20 min de retentativas por execução
_windsor_inicio = time.monotonic()


def _windsor_get_json(url):
    for tentativa in range(1, _WINDSOR_TENTATIVAS + 1):
        try:
            with urllib.request.urlopen(url, timeout=_WINDSOR_TIMEOUT) as resp:
                return json.load(resp)
        except urllib.error.HTTPError as e:
            temporario = e.code == 429 or e.code >= 500
            if not temporario or tentativa == _WINDSOR_TENTATIVAS:
                raise
            motivo = f"HTTP {e.code}"
        except (urllib.error.URLError, TimeoutError, ConnectionError, OSError) as e:
            if tentativa == _WINDSOR_TENTATIVAS:
                raise
            motivo = type(e).__name__
        espera = _WINDSOR_ESPERAS[min(tentativa - 1, len(_WINDSOR_ESPERAS) - 1)]
        if time.monotonic() - _windsor_inicio + espera > _WINDSOR_ORCAMENTO:
            raise TimeoutError(f"Windsor sem resposta; tempo de retentativa esgotado ({motivo})")
        print(f"::warning::Windsor {motivo} (tentativa {tentativa}/{_WINDSOR_TENTATIVAS}); "
              f"tentando de novo em {espera}s", flush=True)
        time.sleep(espera)


class WindsorError(Exception):
    pass


def windsor(api_key, fields, date_from, date_to, connector="facebook", account=ACCOUNT_ID):
    params = urllib.parse.urlencode({
        "api_key": api_key,
        "date_from": date_from,
        "date_to": date_to,
        "fields": ",".join(fields),
        "select_accounts": account,
    })
    url = f"https://connectors.windsor.ai/{connector}?{params}"
    try:
        payload = _windsor_get_json(url)
    except urllib.error.HTTPError as e:
        body = e.read().decode("utf-8", "replace")[:800]
        raise WindsorError(f"{connector} HTTP {e.code}: {body}")
    except Exception as e:
        raise WindsorError(f"{connector} {type(e).__name__}: {e}"[:800])
    rows = payload.get("data", payload) if isinstance(payload, dict) else payload
    if not isinstance(rows, list):
        raise WindsorError(f"{connector} resposta inesperada: {str(payload)[:500]}")
    return rows


def n(v):
    try:
        return float(v or 0)
    except (TypeError, ValueError):
        return 0.0


def is_nc(campaign):
    return NC_MATCH in (campaign or "").lower()


def nc_key(campaign, adset):
    """Chave do conjunto na tela Nova Caucaia. O mesmo nome de conjunto aparece em mais de uma
    campanha (cadastro x site), então a campanha entra no nome para não misturar os números."""
    c = (campaign or "").lower()
    kind = "Cadastro" if "[cadastro]" in c else "Site" if "[site]" in c else (campaign or "").strip()
    return f"{adset} · {kind}"


def save_thumb(url, key):
    """Baixa a miniatura para assets/ads (o link do Meta/Instagram expira em poucos dias)."""
    if not url:
        return None
    url = url.replace("&amp;", "&")
    name = hashlib.sha1(key.encode("utf-8")).hexdigest()[:16]
    existing = glob.glob(os.path.join(ADS_DIR, name + ".*"))
    if existing:
        return "assets/ads/" + os.path.basename(existing[0])
    try:
        req = urllib.request.Request(url, headers={"User-Agent": "Mozilla/5.0 (painel)"})
        with urllib.request.urlopen(req, timeout=60) as resp:
            ctype = (resp.headers.get("Content-Type") or "").split(";")[0].strip()
            data = resp.read()
    except Exception as e:
        print(f"::warning::miniatura não baixada ({key}): {type(e).__name__}")
        return None
    ext = {"image/jpeg": "jpg", "image/png": "png", "image/webp": "webp", "image/avif": "avif",
           "image/gif": "gif"}.get(ctype)
    if not ext:
        if ctype.startswith("video/"):
            return None
        path = urllib.parse.urlparse(url).path.lower()
        ext = next((e for e in ("jpg", "jpeg", "png", "webp", "avif", "gif") if path.endswith("." + e)), "jpg")
    os.makedirs(ADS_DIR, exist_ok=True)
    fn = f"{name}.{ext}"
    with open(os.path.join(ADS_DIR, fn), "wb") as f:
        f.write(data)
    return "assets/ads/" + fn


def load_previous():
    try:
        with open(OUT, encoding="utf-8") as f:
            return json.load(f)
    except Exception:
        return {}


def main() -> int:
    api_key = (os.environ.get("WINDSOR_API_KEY") or "").strip()
    if not api_key:
        print("::error::WINDSOR_API_KEY não definido")
        return 1

    prev_out = load_previous()
    today = datetime.now(TZ).date()
    yesterday = today - timedelta(days=1)
    last7 = ((today - timedelta(days=7)).isoformat(), yesterday.isoformat())
    prev7 = ((today - timedelta(days=14)).isoformat(), (today - timedelta(days=8)).isoformat())
    month = (yesterday.replace(day=1).isoformat(), yesterday.isoformat())
    today_s = today.isoformat()
    recent_from = (today - timedelta(days=2)).isoformat()
    ig_from = (today - timedelta(days=IG_DAYS)).isoformat()

    try:
        daily_rows = windsor(api_key,
            ["date", "campaign", GROUP, "spend", "impressions", "link_clicks", LEAD_FIELD,
             "instagram_profile_visits", "video_thruplay_watched_actions_video_view",
             "actions_post_engagement", "actions_video_view"],
            START_DATE, today_s)

        reach = {}
        for key, (frm, to) in (("last7", last7), ("prev7", prev7), ("month", month)):
            rows = windsor(api_key, ["campaign", GROUP, "reach"], frm, to)
            sets = {}
            for r in rows:
                if not is_nc(r.get("campaign")):
                    continue
                sets[nc_key(r.get("campaign"), r.get(GROUP))] = int(n(r.get("reach")))
            # Alcance da tela Nova Caucaia: consolidado do Meta por campanha (não somado dia a dia).
            crow = windsor(api_key, ["campaign", "reach"], frm, to)
            acc = sum(int(n(r.get("reach"))) for r in crow if is_nc(r.get("campaign")))
            reach[key] = {"account": acc, "campaigns": sets}

        breakdown = {}
        for key, (frm, to) in (("last7", last7), ("month", month)):
            rows = windsor(api_key, ["campaign", "gender", "age", LEAD_FIELD], frm, to)
            g, a = defaultdict(int), defaultdict(int)
            for r in rows:
                if not is_nc(r.get("campaign")):
                    continue
                leads = int(n(r.get(LEAD_FIELD)))
                g[r.get("gender") or "unknown"] += leads
                a[r.get("age") or "unknown"] += leads
            rows = windsor(api_key, ["campaign", "publisher_platform", "device_platform", LEAD_FIELD], frm, to)
            pl, dv = defaultdict(int), defaultdict(int)
            for r in rows:
                if not is_nc(r.get("campaign")):
                    continue
                leads = int(n(r.get(LEAD_FIELD)))
                pl[r.get("publisher_platform") or "unknown"] += leads
                dv[r.get("device_platform") or "unknown"] += leads
            breakdown[key] = {"gender": dict(g), "age": dict(a), "platform": dict(pl), "device": dict(dv)}

        bud_rows = windsor(api_key, ["campaign", "campaign_objective", "campaign_effective_status",
                                     "campaign_daily_budget", GROUP, "adset_effective_status",
                                     "adset_daily_budget"], recent_from, today_s)

        acc_rows = windsor(api_key, ["account_name", "spend_cap", "amount_spent", "account_balance"],
                           recent_from, today_s)

        ad_fields = ["campaign", GROUP, "ad_id", "ad_name", "thumbnail_url", "ad_preview_shareable_link",
                     "instagram_permalink_url", "spend", LEAD_FIELD, "instagram_profile_visits",
                     "video_thruplay_watched_actions_video_view"]
        ad_rows = {"last7": windsor(api_key, ad_fields, last7[0], last7[1]),
                   "month": windsor(api_key, ad_fields, month[0], month[1])}

        # ---- Instagram ----
        ig_daily = windsor(api_key, ["date", "views", "reach", "total_interactions",
                                     "accounts_engaged", "views_non_followers"],
                           ig_from, yesterday.isoformat(), "instagram", IG_ACCOUNT)
        # "Novos seguidores" só existe para os últimos 30 dias: consulta separada
        ig_follow = windsor(api_key, ["date", "follower_count"],
                            (today - timedelta(days=30)).isoformat(), yesterday.isoformat(),
                            "instagram", IG_ACCOUNT)
        ig_info = windsor(api_key, ["username", "followers_count", "media_count"],
                          recent_from, today_s, "instagram", IG_ACCOUNT)
        ig_media = windsor(api_key, ["date", "media_id", "media_type", "media_caption", "media_permalink",
                                     "media_thumbnail_url", "media_url", "media_views", "media_reach",
                                     "media_engagement", "media_saved", "media_shares", "media_follows"],
                           (today - timedelta(days=60)).isoformat(), today_s, "instagram", IG_ACCOUNT)
    except WindsorError as e:
        print(f"::error::ERRO Windsor {e}")
        return 1

    if not daily_rows:
        print("Windsor retornou 0 linhas; mantendo metrics.json anterior")
        return 0

    # ---- séries diárias: Nova Caucaia por conjunto; perfil por campanha ----
    daily = defaultdict(lambda: defaultdict(lambda: [0.0, 0, 0, 0]))
    pads = defaultdict(lambda: defaultdict(lambda: [0.0, 0, 0, 0, 0, 0]))
    acc_daily_spend = defaultdict(float)
    for r in daily_rows:
        camp, d = r.get("campaign"), r.get("date")
        if not camp or not d:
            continue
        acc_daily_spend[d] += n(r.get("spend"))
        if is_nc(camp):
            x = daily[nc_key(camp, r.get(GROUP))][d]
            x[0] += n(r.get("spend"))
            x[1] += int(n(r.get("impressions")))
            x[2] += int(n(r.get("link_clicks")))
            x[3] += int(n(r.get(LEAD_FIELD)))
        else:
            x = pads[camp][d]
            x[0] += n(r.get("spend"))
            x[1] += int(n(r.get("impressions")))
            x[2] += int(n(r.get("instagram_profile_visits")))
            x[3] += int(n(r.get("video_thruplay_watched_actions_video_view")))
            x[4] += int(n(r.get("actions_post_engagement")))
            x[5] += int(n(r.get("actions_video_view")))
    daily_out = {}
    for c, days in daily.items():
        kept = {d: [round(v[0], 2), v[1], v[2], v[3]] for d, v in sorted(days.items()) if any(v)}
        if kept:
            daily_out[c] = kept
    pads_out = {}
    for c, days in pads.items():
        kept = {d: [round(v[0], 2)] + v[1:] for d, v in sorted(days.items()) if any(v)}
        if kept:
            pads_out[c] = kept

    # ---- orçamentos (centavos ÷ 100) ----
    budgets, pcamps, cbo_seen = {}, {}, set()
    for r in bud_rows:
        camp = r.get("campaign")
        if not camp:
            continue
        c_on = r.get("campaign_effective_status") == "ACTIVE"
        cbud = n(r.get("campaign_daily_budget")) / 100
        if not is_nc(camp):
            pc = pcamps.setdefault(camp, {"status": "ACTIVE" if c_on else (r.get("campaign_effective_status") or ""),
                                          "objective": r.get("campaign_objective") or "", "budget": 0.0})
            if c_on and r.get("adset_effective_status") == "ACTIVE":
                if cbud:
                    pc["budget"] = round(cbud, 2)
                else:
                    pc["budget"] = round(pc["budget"] + n(r.get("adset_daily_budget")) / 100, 2)
            continue
        if not c_on or r.get("adset_effective_status") != "ACTIVE":
            continue
        k = nc_key(camp, r.get(GROUP))
        if cbud:
            budgets[k] = {"type": "CBO", "daily": round(cbud, 2), "campaign": camp}
        elif r.get("adset_daily_budget") not in (None, ""):
            budgets[k] = {"type": "ABO", "daily": round(n(r.get("adset_daily_budget")) / 100, 2), "campaign": camp}

    acc = acc_rows[0] if acc_rows else {}
    spend7 = sum(v for d, v in acc_daily_spend.items() if last7[0] <= d <= last7[1])
    account = {
        "name": acc.get("account_name") or "Grupo Sancan (Oficial)",
        "spendCap": round(n(acc.get("spend_cap")) / 100, 2),
        "amountSpent": round(n(acc.get("amount_spent")) / 100, 2),
        "balance": round(n(acc.get("account_balance")) / 100, 2),
        "spend7": round(spend7, 2),
    }

    # ---- anúncios ----
    keep_files = set()

    def keep(thumb):
        if thumb:
            keep_files.add(os.path.basename(thumb))
        return thumb

    def group_ads(rows, nc, by_set=True):
        ads = {}
        for r in rows:
            camp, name = r.get("campaign"), r.get("ad_name")
            if not camp or not name or is_nc(camp) != nc:
                continue
            c = nc_key(camp, r.get(GROUP)) if nc else camp
            k = (c, name) if by_set else name
            a = ads.setdefault(k, {"campaign": c if by_set else "", "name": name, "leads": 0, "spend": 0.0,
                                   "visits": 0, "thruplays": 0, "_best": -1, "link": None, "ig": None,
                                   "_thumb": None, "_id": None, "_sets": set()})
            a["_sets"].add(c)
            if not by_set:
                a["campaign"] = c if len(a["_sets"]) == 1 else f"{len(a['_sets'])} conjuntos"
            sp = n(r.get("spend"))
            a["leads"] += int(n(r.get(LEAD_FIELD)))
            a["visits"] += int(n(r.get("instagram_profile_visits")))
            a["thruplays"] += int(n(r.get("video_thruplay_watched_actions_video_view")))
            a["spend"] += sp
            if sp > a["_best"]:
                a["_best"] = sp
                a["link"] = r.get("ad_preview_shareable_link") or a["link"]
                a["ig"] = r.get("instagram_permalink_url") or a["ig"]
                a["_thumb"] = r.get("thumbnail_url") or a["_thumb"]
                a["_id"] = r.get("ad_id")
        return list(ads.values())

    def publish(a, perfil=False):
        thumb = keep(save_thumb(a["_thumb"], a["_id"] or (a["campaign"] + a["name"])))
        o = {"campaign": a["campaign"], "name": a["name"], "spend": round(a["spend"], 2),
             "link": a["link"], "ig": a["ig"], "thumb": thumb}
        if perfil:
            o.update(visits=a["visits"], thruplays=a["thruplays"])
        else:
            o["leads"] = a["leads"]
        return o

    rank = lambda xs: sorted([a for a in xs if a["leads"] > 0], key=lambda a: (-a["leads"], a["spend"]))
    top_ads = [publish(a) for a in rank(group_ads(ad_rows["last7"], True, by_set=False))[:TOP_ADS]]
    ads_by_campaign = {}
    for key, rows in ad_rows.items():
        per = defaultdict(list)
        for a in group_ads(rows, True):
            per[a["campaign"]].append(a)
        ads_by_campaign[key] = {c: [publish(a) for a in rank(xs)[:TOP_ADS_PER_CAMPAIGN]] for c, xs in per.items()}

    prank = lambda xs: sorted([a for a in xs if a["spend"] > 0],
                              key=lambda a: (-a["visits"], -a["thruplays"], a["spend"]))
    p_top = {key: [publish(a, True) for a in prank(group_ads(rows, False))[:TOP_ADS]]
             for key, rows in ad_rows.items()}

    # ---- Instagram ----
    old_p = prev_out.get("profile") or {}
    ig_days = dict(old_p.get("daily") or {})   # guarda o histórico além da janela da API
    nf_by_day = {r.get("date"): r.get("follower_count") for r in ig_follow if r.get("date")}
    for r in ig_daily:
        r = dict(r, follower_count=nf_by_day.get(r.get("date")))
        d = r.get("date")
        if not d:
            continue
        vals = [None if r.get(f) in (None, "") else int(n(r.get(f)))
                for f in ("views", "reach", "follower_count", "total_interactions",
                          "accounts_engaged", "views_non_followers")]
        old = ig_days.get(d)
        # "Novos seguidores" só existe para os últimos 30 dias (null antes disso):
        # não apaga um valor já guardado em uma atualização anterior.
        if old:
            vals = [o if v is None else v for v, o in zip(vals, old)]
        ig_days[d] = vals
    ig_days = {d: ig_days[d] for d in sorted(ig_days)}

    info = ig_info[0] if ig_info else {}
    followers = int(n(info.get("followers_count"))) or (old_p.get("followers") or 0)
    hist = dict(old_p.get("followersHistory") or {})
    if followers:
        hist[today_s] = followers

    posts = []
    for r in ig_media:
        if not r.get("media_id"):
            continue
        posts.append({
            "id": r["media_id"], "date": r.get("date"), "type": r.get("media_type") or "",
            "caption": (r.get("media_caption") or "").strip().split("\n")[0][:140],
            "link": r.get("media_permalink"),
            "_thumb": r.get("media_thumbnail_url") or (r.get("media_url") if r.get("media_type") != "REELS" else None),
            "views": int(n(r.get("media_views"))), "reach": int(n(r.get("media_reach"))),
            "interactions": int(n(r.get("media_engagement"))), "saves": int(n(r.get("media_saved"))),
            "shares": int(n(r.get("media_shares"))),
            "follows": None if r.get("media_follows") in (None, "") else int(n(r.get("media_follows"))),
        })
    posts.sort(key=lambda p: p["date"] or "", reverse=True)
    posts = posts[:TOP_POSTS * 2]
    for p in posts:
        p["thumb"] = keep(save_thumb(p.pop("_thumb"), "ig" + p.pop("id")))

    for f in glob.glob(os.path.join(ADS_DIR, "*")):
        if os.path.basename(f) not in keep_files:
            os.remove(f)

    profile = {
        "username": info.get("username") or old_p.get("username") or "sancanempreendimentos",
        "followers": followers,
        "media": int(n(info.get("media_count"))) or old_p.get("media"),
        "followersHistory": hist,
        "daily": ig_days,
        "ads": pads_out,
        "campaigns": pcamps,
        "topAds": p_top,
        "posts": posts,
    }

    out = {
        "updatedAt": datetime.now(timezone.utc).isoformat(timespec="seconds").replace("+00:00", "Z"),
        "today": today_s,
        "account": account,
        "daily": daily_out,
        "reach": reach,
        "breakdown": breakdown,
        "budgets": budgets,
        "topAds": top_ads,
        "adsByCampaign": ads_by_campaign,
        "profile": profile,
    }
    with open(OUT, "w", encoding="utf-8") as f:
        json.dump(out, f, ensure_ascii=False, separators=(",", ":"))
    print(f"{len(daily_rows)} linhas Meta, {len(daily_out)} conjuntos NC, {len(pads_out)} campanhas de perfil, "
          f"{len(ig_days)} dias de Instagram, {followers} seguidores")
    return 0


if __name__ == "__main__":
    sys.exit(main())
