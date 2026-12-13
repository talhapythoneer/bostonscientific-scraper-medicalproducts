"""
Boston Scientific eCommerce (US) product scraper.

How the site works
------------------
ecommerce.bostonscientific.com is an Angular (SAP Spartacus) single-page app.
The HTML is an empty shell: all content comes from the SAP Commerce OCC API at
api-p1-ecommerce.bostonscientific.com. The scraper uses that API for discovery,
variant data, GTINs, descriptions and images. It uses a real browser (Selenium)
only for what the app builds client-side: the breadcrumbs, the variant dropdown
and the "Product details" tabs ("Technical description" etc.). Those tabs are
built from a large set of display rules in the app, so the scraper reads them
from the rendered page. That way they match exactly what a visitor sees.

The "Indications, Safety, and Warnings" link usually redirects to the eLabeling
site with a search built in (…/healthcare-professionals.html#q=<term>). That
page is a Coveo search. The scraper runs the same Coveo query and checks which
result really lists the product's codes or GTINs. If the first result does not,
it searches by product code, and it records the match method for QA. Links that
go straight to a PDF or a web page get that document's text instead.

Usage
-----
    python bsc_scraper.py --discover                  # build output/discovery.json
    python bsc_scraper.py --sample 25 --out bsc_products_sample
    python bsc_scraper.py                             # full run (resumable)
    python bsc_scraper.py --codes 1197-01 1515-01 --out custom
"""

import argparse
import base64
import hashlib
import json
import logging
import random
import re
import threading
import time
from concurrent.futures import ThreadPoolExecutor, as_completed
from datetime import datetime, timezone
from pathlib import Path
from urllib.parse import parse_qs, unquote, urlsplit

from bs4 import BeautifulSoup
from curl_cffi import requests

SITE = "https://ecommerce.bostonscientific.com"
STORE = f"{SITE}/en_US/USD"
API = "https://api-p1-ecommerce.bostonscientific.com"
OCC = f"{API}/occ/v2/ecom-spa"
LOCALE = {"locale": "en_US", "curr": "USD"}
SITEMAP_INDEX = f"{SITE}/en/USD/sitemap.xml"
PRODUCT_FIELDS = "FULL,webProductName,manufacturer,name"
REFERENCE_FIELDS = "references(referenceType,target(code,name,webProductName,url))"
# product reference types -> section titles on the page
REFERENCE_SECTIONS = {"UPSELLING": "Frequently bought together", "SIMILAR": "Alternative products",
                      "COMPATIBLE_ITEMS": "Compatible items", "ACCESSORIES": "Accessories"}
API_HEADERS = {"Accept": "application/json", "Origin": SITE, "Referer": SITE + "/"}

ELABELING_PAGE = "https://www.bostonscientific.com/elabeling/us/en/home/healthcare-professionals.html"
COVEO_SEARCH = "https://platform.cloud.coveo.com/rest/search/v2"
COVEO_RESULTS = 10
EXAMPLE_PRODUCT = "1197-01"  # base product of M001314021, the page the client referenced

ROOT = Path(__file__).resolve().parent
OUT_DIR = ROOT / "output"
IMG_DIR = OUT_DIR / "images"
DISCOVERY_FILE = OUT_DIR / "discovery.json"
ISW_CACHE_FILE = OUT_DIR / "isw_cache.json"

ISW_LINK_TEXT = re.compile(r"indications|important safety information", re.I)

log = logging.getLogger("bsc")
_local = threading.local()
_api_lock = threading.Lock()
_last_api_call = [0.0]
API_DELAY = 0.4  # seconds between API calls (across all threads), set from --delay


# --------------------------------------------------------------------------- #
# HTTP
# --------------------------------------------------------------------------- #
def session():
    if not hasattr(_local, "s"):
        _local.s = requests.Session(impersonate="chrome", timeout=60)
    return _local.s


def _throttle():
    with _api_lock:
        wait = _last_api_call[0] + API_DELAY - time.time()
        if wait > 0:
            time.sleep(wait)
        _last_api_call[0] = time.time()


def http(method, url, retries=5, ok=(200,), **kw):
    for attempt in range(1, retries + 1):
        _throttle()
        try:
            t0 = time.time()
            r = session().request(method, url, **kw)
            if time.time() - t0 > 5:
                log.debug("slow request %.1fs: %s", time.time() - t0, url[:150])
            if r.status_code in ok or r.status_code in (400, 401, 404, 419):
                return r
            log.warning("HTTP %s on %s (attempt %d)", r.status_code, url[:150], attempt)
        except Exception as e:  # connection resets, timeouts
            log.warning("%s on %s (attempt %d)", type(e).__name__, url[:150], attempt)
            _local.__dict__.pop("s", None)
        time.sleep(min(60, 2 ** attempt) + random.random())
    raise RuntimeError(f"Failed after {retries} attempts: {url}")


def api(path, **params):
    r = http("GET", f"{OCC}/{path}", params={**params, **LOCALE}, headers=API_HEADERS)
    if r.status_code != 200:
        return None
    return json.loads(r.content)


def product_api(code):
    return api(f"products/{code}", fields=PRODUCT_FIELDS)


def media_url(path):
    return path if path.startswith("http") else API + path


def page_url(path):
    return STORE + path if path else None


# --------------------------------------------------------------------------- #
# Text helpers
# --------------------------------------------------------------------------- #
def clean(text):
    if text is None:
        return None
    text = text.replace("\xa0", " ").replace("​", "")
    text = re.sub(r"[ \t]+", " ", text)
    text = re.sub(r"\s*\n\s*", "\n", text)
    return text.strip() or None


BLOCK_TAGS = ["p", "div", "li", "ul", "ol", "tr", "table", "hr", "h1", "h2", "h3", "h4", "h5", "h6", "section"]


def html_to_text(html):
    """Readable text: line breaks only at <br> and block elements, not at inline tags."""
    if not html:
        return None
    soup = BeautifulSoup(html, "lxml")
    for br in soup.find_all("br"):
        br.replace_with("\n")
    for block in soup.find_all(BLOCK_TAGS):
        block.insert_before("\n")
        block.insert_after("\n")
    return clean(soup.get_text(""))


def strip_angular(html):
    """Remove Angular's _ngcontent/_nghost attributes and empty comments; None if no text is left."""
    if not html:
        return None
    html = re.sub(r'\s_ng(content|host)-[\w-]+=""', "", html)
    html = re.sub(r"<!--.*?-->", "", html, flags=re.S)
    html = re.sub(r'\sclass="(ng-[\w-]+\s?)+"', "", html)
    return clean(html) if html_to_text(html) else None


def after_label(text):
    """'Product number: M001314021' -> 'M001314021'."""
    if not text:
        return None
    return clean(text.split(":", 1)[-1])


def is_empty_spec(v):
    return v in (None, "", 0, 0.0, False, "0", "0.0") or v == {} or v == []


# --------------------------------------------------------------------------- #
# Discovery: full search + every category + sitemap
# --------------------------------------------------------------------------- #
def search_all(query):
    """All base products for a search query (paginated)."""
    out, page = [], 0
    while True:
        d = api("products/search", query=query, pageSize=100, currentPage=page,
                fields="products(code,name,url,variantOptions(code)),pagination")
        products = (d or {}).get("products") or []
        out.extend(products)
        total_pages = ((d or {}).get("pagination") or {}).get("totalPages", 0)
        page += 1
        if not products or page >= total_pages:
            return out


def sitemap_locs():
    idx = http("GET", SITEMAP_INDEX).text
    locs = {"product": [], "category": []}
    for sm in re.findall(r"<loc>(.*?)</loc>", idx):
        sm = sm.replace("&amp;", "&")
        kind = "product" if "/PRODUCT-" in sm else "category" if "/CATEGORY-" in sm else None
        if not kind:
            continue
        # sitemap index points at the internal SAP host; the public API host serves the same files
        alt = re.sub(r"^https?://[^/]+", API, sm)
        r = http("GET", sm, retries=2)
        if r.status_code != 200:
            r = http("GET", alt)
        locs[kind] += [u.strip() for u in re.findall(r"<loc>(.*?)</loc>", r.text)]
    return locs


def discover():
    entries = {}

    def add(code, source, name=None, url=None, variants=None, category=None):
        e = entries.setdefault(code, {"code": code, "name": None, "url": None, "variant_codes": [],
                                      "sources": [], "categories": []})
        e["name"] = e["name"] or name
        e["url"] = e["url"] or url
        if variants and not e["variant_codes"]:
            e["variant_codes"] = variants
        if source not in e["sources"]:
            e["sources"].append(source)
        if category and category not in e["categories"]:
            e["categories"].append(category)

    log.info("Discovery 1/3: full catalog search")
    for p in search_all(":relevance"):
        add(p["code"], "search", p.get("name"), p.get("url"),
            [v["code"] for v in p.get("variantOptions") or []])
    log.info("  %d base products from search", len(entries))

    log.info("Discovery 2/3: sitemaps")
    locs = sitemap_locs()
    for u in locs["product"]:
        if "/p/" in u:
            path = "/" + u.split("/en_US/USD/", 1)[-1]
            add(u.rstrip("/").rsplit("/p/", 1)[1], "sitemap", url=path)
    cat_codes = sorted({u.rstrip("/").rsplit("/c/", 1)[1] for u in locs["category"] if "/c/" in u})
    log.info("  %d product URLs, %d categories in sitemap", len(locs["product"]), len(cat_codes))

    log.info("Discovery 3/3: drilling into %d categories", len(cat_codes))
    for i, cat in enumerate(cat_codes, 1):
        for p in search_all(f":relevance:allCategories:{cat}"):
            add(p["code"], "category", p.get("name"), p.get("url"),
                [v["code"] for v in p.get("variantOptions") or []], category=cat)
        if i % 50 == 0:
            log.info("  %d/%d categories, %d entries", i, len(cat_codes), len(entries))

    data = {"discovered_at": now(), "total_entries": len(entries),
            "entries": sorted(entries.values(), key=lambda e: (e["url"] or "~", e["code"]))}
    OUT_DIR.mkdir(exist_ok=True)
    DISCOVERY_FILE.write_text(json.dumps(data, indent=1, ensure_ascii=False), encoding="utf-8")
    by_src = {s: sum(s in e["sources"] for e in entries.values()) for s in ("search", "category", "sitemap")}
    log.info("Discovery done: %d entries %s", len(entries), by_src)
    return data


# --------------------------------------------------------------------------- #
# Images
# --------------------------------------------------------------------------- #
FORMAT_PREFERENCE = ["superZoom", "zoom", "product", "superZoomWeb", "productWeb", "thumbnail"]


def pick_images(images):
    """Largest rendition of every gallery image, in gallery order."""
    gallery = [i for i in images or [] if i.get("imageType") == "GALLERY"]
    if not gallery:
        gallery = [dict(i, galleryIndex=0) for i in images or [] if i.get("imageType") == "PRIMARY"]
    by_index = {}
    for img in gallery:
        by_index.setdefault(img.get("galleryIndex", 0), []).append(img)
    picked = []
    for idx in sorted(by_index):
        options = by_index[idx]
        options.sort(key=lambda i: FORMAT_PREFERENCE.index(i["format"]) if i.get("format") in FORMAT_PREFERENCE else 99)
        picked.append(options[0])
    return picked


def download_image(url, folder, image_cache):
    key = url.split("?")[0]
    if key in image_cache:
        return image_cache[key]
    name = re.sub(r"[^\w.\-]+", "_", key.rsplit("/", 1)[-1])
    # some media names carry the extension mid-name (SEE-200-1.jpg-1400Wx1400H)
    m = re.match(r"(.+?)\.(jpe?g|png|gif|webp)[-_](.+)$", name, re.I)
    if m:
        name = f"{m.group(1)}-{m.group(3)}.{m.group(2)}"
    dest = IMG_DIR / folder / name
    if not dest.suffix:
        dest = dest.with_name(name + ".jpg")
    if not dest.exists():
        r = http("GET", url)
        if r.status_code != 200 or not r.content:
            log.warning("Image failed (%s): %s", r.status_code, url[:120])
            return None
        dest.parent.mkdir(parents=True, exist_ok=True)
        dest.write_bytes(r.content)
    rel = dest.relative_to(OUT_DIR).as_posix()
    image_cache[key] = rel
    return rel


# --------------------------------------------------------------------------- #
# Browser (rendered page: breadcrumbs, dropdown, product-details tabs)
# --------------------------------------------------------------------------- #
READ_PAGE_JS = r"""
const q = (s, r) => (r || document).querySelector(s);
const qa = (s, r) => Array.from((r || document).querySelectorAll(s));
const txt = e => e ? e.innerText.trim() : null;
const intro = q('app-bsc-pdp-intro');
return {
  url: location.href,
  breadcrumbs: qa('app-bsc-breadcrumb li').map(li => {
      const a = q('a', li);
      return {name: txt(li), url: a && !li.classList.contains('last-child') ? a.href : null};
  }),
  manufacturer: txt(q('.product-name .manufacturer', intro)),
  name: txt(q('.product-name .product-material', intro)),
  sku: txt(q('.sku', intro)),
  gtin: txt(q('.gtin', intro)),
  description_html: q('.product-description', intro) ? q('.product-description', intro).innerHTML : null,
  dropdown: qa('#product-variant-selector option').map(o => ({value: o.value, text: o.innerText.trim(), selected: o.selected})),
  disclaimer: txt(q('app-bsc-pdp-product-disclaimer')),
  references: qa('bsc-product-references').map(r => txt(r)).filter(Boolean),
};
"""

TAB_SCOPE = "app-bsc-pdp-product-details [role=tab], app-bsc-pdp-product-specifications [role=tab]"

READ_PANEL_JS = r"""
const panel = document.getElementById(arguments[0]);
if (!panel) return null;
const rows = Array.from(panel.querySelectorAll('tr')).map(tr =>
    Array.from(tr.querySelectorAll('th,td')).map(c => c.innerText.trim())).filter(r => r.some(Boolean));
return {text: panel.innerText.trim(), html: panel.innerHTML, rows: rows};
"""


def new_driver():
    from selenium import webdriver
    opts = webdriver.ChromeOptions()
    opts.add_argument("--headless=new")
    opts.add_argument("--window-size=1400,1000")
    opts.add_argument("--disable-gpu")
    opts.add_argument("--log-level=3")
    opts.add_experimental_option("excludeSwitches", ["enable-logging"])
    opts.add_experimental_option("prefs", {"profile.managed_default_content_settings.images": 2})
    opts.page_load_strategy = "eager"
    d = webdriver.Chrome(options=opts)
    d.set_page_load_timeout(90)
    return d


def driver():
    if not hasattr(_local, "driver"):
        _local.driver = new_driver()
        _local.driver_uses = 0
    return _local.driver


def reset_driver():
    d = getattr(_local, "driver", None)
    if d:
        try:
            d.quit()
        except Exception:
            pass
    _local.__dict__.pop("driver", None)


def wait_for_sku(d, code, timeout=45, accept_other_after=None):
    """
    Wait until the intro block shows this product number, then let the tabs render.
    Returns "ok", "other" (page settled on a different product number, only when
    accept_other_after is set), "error_page" (the site's error page) or "timeout".
    """
    from selenium.webdriver.common.by import By
    start = time.time()
    while time.time() - start < timeout:
        if d.find_elements(By.CSS_SELECTOR, "app-bsc-ecom-error-page"):
            return "error_page"
        els = d.find_elements(By.CSS_SELECTOR, "app-bsc-pdp-intro .sku")
        if els:
            try:
                if re.search(rf"(?<![\w-]){re.escape(code)}(?![\w-])", els[0].text):
                    time.sleep(1.0)
                    return "ok"
                if accept_other_after and time.time() - start > accept_other_after and els[0].text.strip():
                    time.sleep(1.0)
                    return "other"
            except Exception:  # element replaced while reading
                pass
        time.sleep(0.3)
    return "timeout"


def read_rendered(d):
    from selenium.webdriver.common.by import By
    # breadcrumbs can render a moment after the product block; give them a few seconds
    end = time.time() + 6
    while time.time() < end and not d.find_elements(By.CSS_SELECTOR, "app-bsc-breadcrumb li"):
        time.sleep(0.3)
    data = d.execute_script(READ_PAGE_JS)
    tabs = []
    for tab in d.find_elements(By.CSS_SELECTOR, TAB_SCOPE):
        title = clean(tab.get_attribute("innerText"))
        if not title:
            continue
        d.execute_script("arguments[0].click()", tab)
        time.sleep(0.4)
        panel_id = (tab.get_attribute("aria-controls") or tab.get_attribute("id") or "").removesuffix("Tab")
        panel = d.execute_script(READ_PANEL_JS, panel_id) or {}
        tabs.append({"tab": title, "text": clean(panel.get("text")), "rows": panel.get("rows") or [],
                     "html": strip_angular(panel.get("html"))})
    # after a dropdown switch Angular can re-order the tabs; use the order of a fresh page load
    order = {"product details": 0, "technical description": 1}
    tabs.sort(key=lambda t: order.get(t["tab"].lower(), 2))
    data["tabs"] = tabs
    return data


def render_variants(variants):
    """Render each variant page. Uses the dropdown like a visitor does, falls back to direct loads."""
    from selenium.webdriver.support.ui import Select
    from selenium.webdriver.common.by import By

    results = {}
    d = driver()
    _local.driver_uses += 1
    current = None
    for v in variants:
        code, path = v["code"], v["url"]
        status, t0, how = None, time.time(), "dropdown"
        # switch through the dropdown when the variant is listed in it
        if current is not None:
            try:
                sel = d.find_elements(By.ID, "product-variant-selector")
                if sel:
                    values = [o.get_attribute("value") for o in Select(sel[0]).options]
                    if path in values:
                        Select(sel[0]).select_by_value(path)
                        status = wait_for_sku(d, code, timeout=25)
            except Exception as e:
                log.debug("Dropdown switch failed for %s: %s", code, e)
        if status != "ok":
            how = "direct"
            for attempt in range(2):
                try:
                    d.get(page_url(path))
                    status = wait_for_sku(d, code, accept_other_after=12)
                except Exception as e:
                    log.warning("Browser error on %s: %s", code, type(e).__name__)
                    status = "browser_error"
                    reset_driver()
                    d = driver()
                if status in ("ok", "other", "error_page"):
                    break
        if status == "error_page":
            log.warning("Site shows its error page for %s", code)
            results[code] = {"page_status": "site_error_page"}
            current = None
            continue
        if status not in ("ok", "other"):
            log.warning("Page for %s did not render (%s)", code, status)
            results[code] = {"page_status": f"not_rendered_{status}"}
            current = None
            continue
        try:
            page = read_rendered(d)
            page["page_status"] = "ok" if status == "ok" else "shows_other_product_number"
            results[code] = page
            current = code
            log.debug("  %s via %s in %.1fs", code, how, time.time() - t0)
        except Exception as e:
            log.warning("Read failed on %s: %s", code, e)
            results[code] = {"page_status": "read_failed"}
    if _local.driver_uses >= 40:  # keep Chrome memory in check
        reset_driver()
    return results


# --------------------------------------------------------------------------- #
# Indications, Safety, and Warnings
# --------------------------------------------------------------------------- #
_coveo = {"token": None, "org": None, "exp": 0}
_coveo_lock = threading.Lock()


def coveo_token():
    with _coveo_lock:
        if _coveo["token"] and _coveo["exp"] - time.time() > 600:
            return _coveo["token"], _coveo["org"]
        html = http("GET", ELABELING_PAGE).text
        token = re.search(r'searchTokenStripped\s*=\s*"([^"]+)"', html) or re.search(r'TokenStripped\s*=\s*"(eyJ[^"]+)"', html)
        org = re.search(r'organizationIdStripped\s*=\s*"([^"]+)"', html)
        if not token:
            raise RuntimeError("Coveo search token not found on the eLabeling page")
        tok = token.group(1)
        payload = json.loads(base64.urlsafe_b64decode(tok.split(".")[1] + "=="))
        _coveo.update(token=tok, org=org.group(1) if org else payload.get("organization"),
                      exp=payload.get("exp", time.time() + 3600))
        return _coveo["token"], _coveo["org"]


def coveo_search(query, n=COVEO_RESULTS):
    form = {
        "q": query, "searchHub": "elabeling_HCP", "locale": "en", "firstResult": 0,
        "numberOfResults": n, "excerptLength": 200, "filterField": "@foldingcollection",
        "filterFieldRange": 2, "parentField": "@foldingchild", "childField": "@foldingparent",
        "enableDidYouMean": "true", "sortCriteria": "relevancy", "retrieveFirstSentences": "true",
        "timezone": "America/New_York", "enableQuerySyntax": "false", "enableDuplicateFiltering": "false",
        "allowQueriesWithoutKeywords": "true",
        "context": json.dumps({"country": "us", "locale": "en", "audience": "healthcare-professionals",
                               "aem_environment": "www.bostonscientific.com"}),
    }
    for attempt in range(2):
        token, org = coveo_token()
        r = http("POST", f"{COVEO_SEARCH}?organizationId={org}", data=form,
                 headers={"Authorization": f"Bearer {token}", "Accept": "application/json",
                          "Origin": "https://www.bostonscientific.com", "Referer": ELABELING_PAGE})
        if r.status_code in (401, 419):
            _coveo["exp"] = 0  # force a fresh token
            continue
        return json.loads(r.content)
    raise RuntimeError("Coveo search unauthorized")


def _list(v):
    if v is None:
        return []
    items = v if isinstance(v, list) else re.split(r"[;,]", v)
    return [s.strip() for s in items if s and s.strip()]


def us_publish_date(raw):
    """'Effective From Date' as the US eLabeling page shows it."""
    try:
        blob = json.loads((raw.get("bsci_countrypublishdate") or "").strip())
        for entry in blob.get("countriesWithPublishDates", []):
            if "us" in entry:
                return datetime.strptime(entry["us"], "%b-%d-%Y").strftime("%Y-%m-%d")
    except Exception:
        pass
    ts = raw.get("bsci_publishdate")
    return datetime.fromtimestamp(ts / 1000, timezone.utc).strftime("%Y-%m-%d") if ts else None


def format_result(rank, res):
    raw = res.get("raw", {})
    return {
        "rank": rank,
        "product_names": _list(raw.get("bsci_producttradename")),
        "literature_type": ", ".join(_list(raw.get("bsci_literaturetype"))) or None,
        "description": clean(raw.get("bsci_desc")),
        "product_codes": _list(raw.get("bsci_model")),
        "applicable_to": clean(raw.get("bsci_applicableto")),
        "country_characteristics": clean(raw.get("bsci_countrycharacteristics")),
        "udi_di_gtin": _list(raw.get("bsci_udi")),
        "part_number": ", ".join(_list(raw.get("bsci_partnumber"))) or None,
        "effective_from_date": us_publish_date(raw),
        "safety_related": raw.get("bsci_safetyrelated"),
        "medical_specialties": _list(raw.get("bsci_medicalspecialties")),
        "product_categories": [clean(c) for c in _list(raw.get("bsci_productcategories"))],
        "document_title": res.get("title"),
        "document_url": res.get("clickUri"),
        "see_also": [{"title": c.get("title"), "url": c.get("clickUri"),
                      "literature_type": ", ".join(_list(c.get("raw", {}).get("bsci_literaturetype")))}
                     for c in res.get("childResults") or []],
    }


def find_match(results, codes, gtins):
    for rank, res in enumerate(results, 1):
        raw = res.get("raw", {})
        mc = sorted(codes & set(_list(raw.get("bsci_model"))))
        mg = sorted(gtins & set(_list(raw.get("bsci_udi"))))
        if mc or mg:
            return rank, res, mc, mg
    return None


def pdf_text(content):
    import pymupdf
    blocks = []
    with pymupdf.open(stream=content, filetype="pdf") as doc:
        for page in doc:
            # one text block = one paragraph / bullet; join its wrapped lines
            for b in page.get_text("blocks", sort=True):
                if b[6] == 0:
                    text = re.sub(r"\s*\n\s*", " ", b[4]).strip()
                    if text:
                        blocks.append(text)
    text = "\n".join(blocks)
    text = re.sub(r"(?m)^([•\-–▪●])\n", r"\1 ", text)  # bullet glyph alone on its line
    return clean(text)


def resolve_link(url):
    """Follow an ISW link once. Shared by every product that uses it."""
    info = {"link_url": url, "resolved_url": None, "type": None}
    if not url.lower().startswith("http"):
        info["type"] = "empty_link"
        info["note"] = "The link on the product page has no usable URL."
        return info
    if "acrobat.adobe.com" in url:
        info["type"] = "adobe_document_cloud_viewer"
        info["note"] = "Opens in Adobe's online viewer, which does not expose the document text."
        return info
    r = http("GET", url, retries=3, allow_redirects=True)
    final = str(r.url)
    info["resolved_url"] = final
    info["http_status"] = r.status_code
    ctype = (r.headers.get("content-type") or "").lower()
    frag = parse_qs(urlsplit(final).fragment)
    if "/elabeling/" in final and "q" in frag:
        info["type"] = "elabeling_search"
        info["search_query"] = unquote(frag["q"][0])
    elif r.status_code != 200:
        info["type"] = "broken_link"
    elif "pdf" in ctype or final.lower().split("?")[0].endswith(".pdf"):
        info["type"] = "pdf"
        try:
            info["text"] = pdf_text(r.content)
        except Exception as e:
            info["text"] = None
            info["note"] = f"PDF text extraction failed: {e}"
    else:
        info["type"] = "web_page"
        soup = BeautifulSoup(r.content, "lxml")
        for t in soup(["script", "style", "noscript"]):
            t.decompose()
        main = soup.find("main")
        if main is None:  # no <main>: drop the site header/footer/nav instead
            for t in soup(["header", "footer", "nav"]):
                t.decompose()
            main = soup.body or soup
        # a <footer> inside <main> is part of the ISW content (caution / trademark lines), keep it
        info["title"] = clean(soup.title.get_text()) if soup.title else None
        info["text"] = clean(main.get_text("\n"))
    return info


class IswCache:
    def __init__(self):
        self.lock = threading.Lock()
        self.links = {}
        self.searches = {}
        if ISW_CACHE_FILE.exists():
            d = json.loads(ISW_CACHE_FILE.read_text(encoding="utf-8"))
            self.links, self.searches = d.get("links", {}), d.get("searches", {})

    def save(self):
        with self.lock:
            ISW_CACHE_FILE.write_text(json.dumps({"links": self.links, "searches": self.searches},
                                                 ensure_ascii=False), encoding="utf-8")

    def link(self, url):
        if url not in self.links:
            self.links[url] = resolve_link(url)
        return self.links[url]

    def search(self, q):
        if q not in self.searches:
            d = coveo_search(q)
            self.searches[q] = {"total": d.get("totalCount"), "results": d.get("results", [])}
        return self.searches[q]


def isw_for_link(link_text, url, codes, gtins, search_codes, cache):
    info = dict(cache.link(url))
    info["link_text"] = link_text
    if info["type"] != "elabeling_search":
        return info

    # Run the query the link was built with, as the page does
    q = info["search_query"]
    first = cache.search(q)
    info["search_url"] = info["resolved_url"]
    info["total_results"] = first["total"]
    results = first["results"]
    info["first_result"] = format_result(1, results[0]) if results else None

    hit = find_match(results, codes, gtins)
    if hit:
        rank, res, mc, mg = hit
        method = "first_result" if rank == 1 else "later_result_in_linked_search"
    else:
        # the linked search did not list this product: search eLabeling by product code
        hit = None
        for code in search_codes[:3]:
            alt = cache.search(code)
            hit = find_match(alt["results"], codes, gtins)
            if hit:
                info["fallback_search_query"] = code
                info["fallback_search_url"] = f"{ELABELING_PAGE}#q={code}"
                break
        if hit:
            rank, res, mc, mg = hit
            method = "product_code_search"
        else:
            rank, res, mc, mg = (1, results[0], [], []) if results else (None, None, [], [])
            method = "unverified_first_result" if results else "no_results"

    info["match"] = {
        "method": method,
        "rank": rank,
        "verified": bool(mc or mg),
        "matched_product_codes": mc,
        "matched_gtins": mg,
    }
    info["result"] = format_result(rank, res) if res else None
    # keep the first result separately only when it differs from the matched one
    if info["result"] and info["first_result"] and info["result"]["document_url"] == info["first_result"]["document_url"]:
        info["first_result"] = None
    return info


# --------------------------------------------------------------------------- #
# Product scraping
# --------------------------------------------------------------------------- #
def now():
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def real_variant_options(d):
    """
    Customer-facing variants. RMVariantProduct options without a name or GTIN are
    internal placeholders (the site shows the base product itself, e.g. 8105);
    named ones are real pages (e.g. L311 -> 60L311-102).
    """
    options = d.get("variantOptions") or []
    if "RMVariant" in (d.get("variantType") or ""):
        return [o for o in options if o.get("name") or o.get("gtin")]
    return options


def dropdown_options(d):
    return (d.get("baseOptions") or [{}])[0].get("options") or []


def resolve_group(code):
    """
    Work out which product page group a code belongs to.
    Returns (base_code, base_json, variants, hidden_codes, api_cache).
    `variants` are the products listed in the page's "Select product" dropdown
    (or the product itself for single pages). Variants that exist in the catalog
    but are not in the dropdown have no working page; their codes go to hidden_codes.
    """
    cache = {}
    d = product_api(code)
    if not d:
        return None
    cache[d["code"]] = d
    base = d
    if not real_variant_options(d) and d.get("baseProduct"):
        b = product_api(d["baseProduct"])
        if b and real_variant_options(b):
            base = b
    options = real_variant_options(base)
    if not options:  # single product page
        return base["code"], base, [{"code": base["code"], "url": base.get("url")}], [], cache

    # the dropdown is in each variant's data; take it from the requested code or the first variant
    probe = d if d["code"] != base["code"] else None
    if probe is None:
        probe = product_api(options[0]["code"]) or {}
        if probe.get("code"):
            cache[probe["code"]] = probe
    listed = dropdown_options(probe)
    if listed:
        variants = [{"code": o["code"], "url": o.get("url")} for o in listed]
    else:
        variants = [{"code": o["code"], "url": o.get("url")} for o in options]
    shown = {v["code"] for v in variants}
    hidden = [o["code"] for o in options if o["code"] not in shown]
    return base["code"], base, variants, hidden, cache


def specs_from_api(d):
    out = {}
    for key in ("technicalSpecs", "cardiologyTechnicalSpecs"):
        for k, v in (d.get(key) or {}).items():
            if k != "technicalDetail" and not is_empty_spec(v):
                out[k] = v
    return out


def description_links(description_html):
    soup = BeautifulSoup(description_html or "", "lxml")
    return [{"text": clean(a.get_text(" ")), "url": a["href"].strip()} for a in soup.find_all("a", href=True)]


def isw_links(description_html):
    return [(link["text"], link["url"]) for link in description_links(description_html)
            if link["text"] and ISW_LINK_TEXT.search(link["text"])]


def scrape_product(entry_code, isw_cache):
    group = resolve_group(entry_code)
    if not group:
        log.warning("No product data for %s", entry_code)
        return None
    base_code, base, variants, hidden, api_data = group
    folder = re.sub(r"[^\w\-]+", "_", base_code)

    # API data per variant
    refs = {}
    for v in variants:
        if v["code"] not in api_data:
            api_data[v["code"]] = product_api(v["code"])
        r = api(f"products/{v['code']}/references", fields=REFERENCE_FIELDS, pageSize=50)
        refs[v["code"]] = (r or {}).get("references") or []
        v["url"] = (api_data.get(v["code"]) or {}).get("url") or v["url"]
    dropdown_codes = [v["code"] for v in variants] if len(variants) > 1 or real_variant_options(base) else []
    ordered = variants

    t0 = time.time()
    rendered = render_variants([v for v in ordered if v["url"]])
    log.debug("%s rendered %d pages in %.1fs", base_code, len(ordered), time.time() - t0)

    image_cache = {}
    out_variants = []
    all_codes, all_gtins, isw_seen = set(), set(), {}
    dead = []
    for v in ordered:
        code = v["code"]
        d = api_data.get(code) or {}
        page = rendered.get(code) or {}
        if page.get("page_status") == "site_error_page":
            # listed in the catalog/sitemap, but the site itself shows its 404 page
            dead.append({"product_number": code, "url": page_url(d.get("url") or v["url"])})
            continue
        selected = ((d.get("baseOptions") or [{}])[0].get("selected") or {})
        images = []
        for img in pick_images(d.get("images")):
            url = media_url(img["url"])
            images.append({"url": url, "local_path": download_image(url, folder, image_cache),
                           "alt": img.get("altText")})
        tabs = page.get("tabs") or []
        tech = next((t for t in tabs if t["tab"].lower().startswith("technical")), None)
        # the API's description is the HTML the page renders, without framework markup
        description_html = clean(d.get("description")) or strip_angular(page.get("description_html"))
        for text, href in isw_links(description_html):
            isw_seen.setdefault(href, text)
        all_codes.add(code)
        if d.get("gtin"):
            all_gtins.add(d["gtin"])

        out_variants.append({
            "product_number": code,
            "gtin": d.get("gtin"),
            "page_status": page.get("page_status"),
            "page_product_number": after_label(page.get("sku")),
            "page_gtin": after_label(page.get("gtin")),
            "url": page_url(d.get("url") or v["url"]),
            "rendered_url": page.get("url"),
            "in_dropdown": code in dropdown_codes,
            "brand": page.get("manufacturer") or d.get("manufacturer"),
            "name": page.get("name") or d.get("webProductName") or d.get("name"),
            "sub_type": d.get("name"),
            "breadcrumbs": page.get("breadcrumbs") or [],
            "categories": [{"code": c.get("code"), "name": c.get("name"), "url": page_url(c.get("url"))}
                           for c in d.get("categories") or []],
            "description_text": html_to_text(description_html),
            "description_html": description_html,
            "description_links": description_links(description_html),
            "variant_attributes": [{"name": q.get("name"), "value": q.get("value")}
                                   for q in selected.get("variantOptionQualifiers") or []],
            "package_quantity": d.get("packageQty"),
            "package_type": d.get("packageType"),
            "technical_description": [{"name": r[0], "value": " ".join(c for c in r[1:] if c).strip() or None}
                                      for r in (tech or {}).get("rows", []) if r],
            "product_details_tabs": tabs,
            "technical_specs_api": specs_from_api(d),
            "images": images,
            "related_products": [
                {"section": REFERENCE_SECTIONS.get(r.get("referenceType"), r.get("referenceType")),
                 "type": r.get("referenceType"), "product_number": (r.get("target") or {}).get("code"),
                 "name": (r.get("target") or {}).get("webProductName") or (r.get("target") or {}).get("name"),
                 "url": page_url((r.get("target") or {}).get("url"))} for r in refs.get(code, [])],
            "disclaimer": page.get("disclaimer") or html_to_text(d.get("approvedDisclaimer")),
            "approved_reference": d.get("approvedProductReference"),
        })

    # ISW: one lookup per distinct link (the client confirmed it is shared by all variants)
    search_codes = [v["product_number"] for v in out_variants if v["in_dropdown"]] or sorted(all_codes)
    isw = []
    for href, text in isw_seen.items():
        try:
            isw.append(isw_for_link(text, href, all_codes, all_gtins, search_codes, isw_cache))
        except Exception as e:
            log.warning("ISW failed for %s (%s): %s", base_code, href, e)
            isw.append({"link_text": text, "link_url": href, "type": "error", "note": str(e)})

    if not out_variants:
        log.warning("%s: every page shows the site's error page, left out of the output", base_code)
    first = out_variants[0] if out_variants else {}
    unique_images, seen = [], set()
    for v in out_variants:
        for img in v["images"]:
            if img["url"] not in seen:
                seen.add(img["url"])
                unique_images.append(img)
    return {
        "base_product_code": base_code,
        "base_product_name": base.get("name"),
        "brand": first.get("brand"),
        "url": first.get("url"),
        "breadcrumbs": first.get("breadcrumbs"),
        "variant_count": len(out_variants),
        "hidden_variant_codes": hidden,
        "dead_pages": dead,
        "images": unique_images,
        "indications_safety_warnings": isw,
        "variants": out_variants,
        "scraped_at": now(),
    }


# --------------------------------------------------------------------------- #
# Runner
# --------------------------------------------------------------------------- #
def load_discovery():
    if not DISCOVERY_FILE.exists():
        return discover()
    return json.loads(DISCOVERY_FILE.read_text(encoding="utf-8"))


def pick_sample(entries, n):
    """Evenly spread over the catalog (entries are sorted by category path), client example first."""
    pool = [e for e in entries if e["url"]]
    step = max(1, len(pool) / n)
    picked = [pool[int(i * step)]["code"] for i in range(n)]
    if EXAMPLE_PRODUCT not in picked:
        picked = [EXAMPLE_PRODUCT] + picked[:-1]
    return picked


def run(codes, out_name, workers):
    OUT_DIR.mkdir(exist_ok=True)
    progress = OUT_DIR / f"{out_name}.progress.jsonl"
    done, done_variants = {}, set()
    if progress.exists():
        for line in progress.read_text(encoding="utf-8").splitlines():
            if line.strip():
                rec = json.loads(line)
                done[rec["base_product_code"]] = rec
                done_variants |= {v["product_number"] for v in rec["variants"]}
                done_variants |= set(rec.get("hidden_variant_codes") or [])
                done_variants |= {x["product_number"] for x in rec.get("dead_pages") or []}
                done_variants.add(rec["base_product_code"])
    todo = [c for c in codes if c not in done_variants]
    log.info("%d entry codes, %d already done, %d to go", len(codes), len(codes) - len(todo), len(todo))

    isw_cache = IswCache()
    lock = threading.Lock()
    counter = [0]

    def work(code):
        with lock:
            if code in done_variants:
                return
        rec = scrape_product(code, isw_cache)
        with lock:
            counter[0] += 1
            if not rec or rec["base_product_code"] in done:
                return
            done[rec["base_product_code"]] = rec
            done_variants.update(v["product_number"] for v in rec["variants"])
            done_variants.update(rec.get("hidden_variant_codes") or [])
            done_variants.update(x["product_number"] for x in rec.get("dead_pages") or [])
            done_variants.add(rec["base_product_code"])
            with progress.open("a", encoding="utf-8") as f:
                f.write(json.dumps(rec, ensure_ascii=False) + "\n")
            log.info("[%d/%d] %s: %d variants, %d images, ISW %s", counter[0], len(todo),
                     rec["base_product_code"], rec["variant_count"], len(rec["images"]),
                     [i.get("match", {}).get("method", i.get("type")) for i in rec["indications_safety_warnings"]])
            if counter[0] % 10 == 0:
                isw_cache.save()

    try:
        if workers <= 1:
            for c in todo:
                try:
                    work(c)
                except Exception as e:
                    log.exception("Failed on %s: %s", c, e)
        else:
            with ThreadPoolExecutor(workers) as ex:
                futs = {ex.submit(work, c): c for c in todo}
                for f in as_completed(futs):
                    if f.exception():
                        log.error("Failed on %s: %s", futs[f], f.exception())
    finally:
        isw_cache.save()
        reset_driver()

    products = sorted((r for r in done.values() if r["variants"]), key=lambda r: r["url"] or "")
    dead = [x for r in done.values() for x in r.get("dead_pages") or []]
    out = {
        "source": STORE,
        "scraped_at": now(),
        "total_products": len(products),
        "total_variants": sum(p["variant_count"] for p in products),
        "products": products,
        # catalog/sitemap entries whose page shows the site's own 404 / error page
        "dead_pages": sorted(dead, key=lambda x: x["product_number"]),
    }
    path = OUT_DIR / f"{out_name}.json"
    path.write_text(json.dumps(out, indent=2, ensure_ascii=False), encoding="utf-8")
    log.info("Wrote %s: %d products, %d variants", path, out["total_products"], out["total_variants"])


def main():
    global API_DELAY
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--discover", action="store_true", help="(re)build output/discovery.json and exit")
    ap.add_argument("--sample", type=int, help="scrape an evenly spread sample of N products")
    ap.add_argument("--codes", nargs="+", help="scrape specific product codes (base or variant)")
    ap.add_argument("--out", default=None, help="output name (default bsc_products / bsc_products_sample)")
    ap.add_argument("--workers", type=int, default=1, help="parallel browsers (default 1)")
    ap.add_argument("--delay", type=float, default=API_DELAY, help="seconds between API requests")
    ap.add_argument("-v", "--verbose", action="store_true")
    a = ap.parse_args()
    logging.basicConfig(level=logging.DEBUG if a.verbose else logging.INFO,
                        format="%(asctime)s %(levelname)s %(message)s", datefmt="%H:%M:%S")
    for noisy in ("selenium", "urllib3", "WDM"):
        logging.getLogger(noisy).setLevel(logging.WARNING)
    API_DELAY = a.delay

    if a.discover:
        discover()
        return
    if a.codes:
        codes, name = a.codes, a.out or "custom"
    else:
        entries = load_discovery()["entries"]
        # a code already listed as a variant of a discovered base is covered by that base
        listed_variants = {c for e in entries for c in e["variant_codes"] if c != e["code"]}
        entries = [e for e in entries if e["code"] not in listed_variants]
        if a.sample:
            codes, name = pick_sample(entries, a.sample), a.out or "bsc_products_sample"
        else:
            codes, name = [e["code"] for e in entries], a.out or "bsc_products"
    run(codes, name, a.workers)


if __name__ == "__main__":
    main()
