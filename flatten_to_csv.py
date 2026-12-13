"""
Flatten the scraper's nested JSON into a CSV with one row per variant (product number).

    python flatten_to_csv.py output/bsc_products_sample.json

Fixed columns come first. Then every variant attribute, Technical description row
and Product details tab found anywhere in the file gets its own column:
"Attribute: <name>", "Tech: <name>", "Tab: <name>". Multi-value cells use " | ".
"""

import csv
import json
import sys
from pathlib import Path

SEP = " | "


def join(values):
    return SEP.join(str(v) for v in values if v not in (None, ""))


def isw_columns(isw_list):
    """ISW columns. A product with several ISW links gets them joined with ' || '."""
    cols = {}

    def put(key, value):
        if value in (None, "", []):
            return
        cols[key] = f"{cols[key]} || {value}" if key in cols else value

    for isw in isw_list:
        put("ISW link text", isw.get("link_text"))
        put("ISW link", isw.get("link_url"))
        put("ISW resolved URL", isw.get("resolved_url"))
        put("ISW type", isw.get("type"))
        put("ISW search query", isw.get("search_query"))
        match = isw.get("match") or {}
        put("ISW match method", match.get("method"))
        put("ISW match verified", match.get("verified"))
        put("ISW match rank", match.get("rank"))
        res = isw.get("result") or {}
        put("ISW product names", join(res.get("product_names") or []))
        put("ISW literature type", res.get("literature_type"))
        put("ISW description", res.get("description"))
        put("ISW product codes", join(res.get("product_codes") or []))
        put("ISW applicable to", res.get("applicable_to"))
        put("ISW UDI-DI (GTIN)", join(res.get("udi_di_gtin") or []))
        put("ISW part number", res.get("part_number"))
        put("ISW effective from date", res.get("effective_from_date"))
        put("ISW safety related", res.get("safety_related"))
        put("ISW medical specialties", join(res.get("medical_specialties") or []))
        put("ISW product categories", join(res.get("product_categories") or []))
        put("ISW document title", res.get("document_title"))
        put("ISW document URL", res.get("document_url"))
        put("ISW text", isw.get("text"))
        put("ISW note", isw.get("note"))
    return cols


def main(path):
    path = Path(path)
    data = json.loads(path.read_text(encoding="utf-8"))
    rows, attr_cols, tech_cols, tab_cols, isw_cols = [], [], [], [], []

    def remember(lst, key):
        if key not in lst:
            lst.append(key)

    for p in data["products"]:
        isw = isw_columns(p.get("indications_safety_warnings") or [])
        for k in isw:
            remember(isw_cols, k)
        for v in p["variants"]:
            row = {
                "Base product code": p["base_product_code"],
                "Base product name": p["base_product_name"],
                "Product number": v["product_number"],
                "GTIN": v["gtin"],
                "Brand": v["brand"],
                "Name": v["name"],
                "Sub type": v["sub_type"],
                "URL": v["url"],
                "Breadcrumbs": " > ".join(b["name"] for b in v["breadcrumbs"]),
                "Category path": " > ".join(c["name"] for c in v["categories"]),
                "In dropdown": v["in_dropdown"],
                "Page status": v["page_status"],
                "Product number on page": v["page_product_number"],
                "Variants on page": p["variant_count"],
                "Package quantity": v["package_quantity"],
                "Package type": v["package_type"],
                "Description": v["description_text"],
                "Image URLs": join(i["url"] for i in v["images"]),
                "Image local paths": join(i["local_path"] for i in v["images"]),
                "Frequently bought together": join(
                    r["product_number"] for r in v["related_products"] if r["type"] == "UPSELLING"),
                "Alternative products": join(
                    r["product_number"] for r in v["related_products"] if r["type"] == "SIMILAR"),
                "Disclaimer": v["disclaimer"],
                "Approved reference": v["approved_reference"],
            }
            for a in v["variant_attributes"]:
                key = f'Attribute: {a["name"]}'
                remember(attr_cols, key)
                row[key] = a["value"]
            for t in v["technical_description"]:
                key = f'Tech: {t["name"]}'
                remember(tech_cols, key)
                row[key] = t["value"]
            for tab in v["product_details_tabs"]:
                if tab["tab"].lower().startswith("technical"):
                    continue
                key = f'Tab: {tab["tab"]}'
                remember(tab_cols, key)
                row[key] = tab["text"]
            row.update(isw)
            rows.append(row)

    fixed = list(rows[0].keys())[:23] if rows else []
    columns = fixed + tab_cols + tech_cols + attr_cols + isw_cols
    out = path.with_suffix(".csv")
    with out.open("w", newline="", encoding="utf-8-sig") as f:
        w = csv.DictWriter(f, fieldnames=columns, extrasaction="ignore")
        w.writeheader()
        w.writerows(rows)
    print(f"Wrote {out}: {len(rows)} rows, {len(columns)} columns")


if __name__ == "__main__":
    main(sys.argv[1] if len(sys.argv) > 1 else "output/bsc_products.json")
