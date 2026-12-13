# Boston Scientific eCommerce Products Scraper

Built by [Talha Pythoneer](https://www.talhapythoneer.com), web scraping and AI agents.

Scrapes the Boston Scientific US eCommerce catalog (ecommerce.bostonscientific.com/en_US/USD). It covers every product page and every variant in each page's "Select product" dropdown. It downloads the product images and looks up the "Indications, Safety, and Warnings" content for each product. The output is a nested JSON file. A second script flattens it to a CSV with one row per product number.

## What it collects

Per product page (base product):

| Field | Source |
|---|---|
| `breadcrumbs` | Breadcrumb trail at the top of the page (rendered) |
| `images[].url`, `images[].local_path` | Product gallery, largest rendition (1400x1400), downloaded locally |
| `indications_safety_warnings` | The "Indications, Safety, and Warnings" link, followed and resolved (see below) |
| `hidden_variant_codes` | Catalog variants that are not in the dropdown and have no working page |

Per variant (each dropdown option, the page content changes per option):

| Field | Source |
|---|---|
| `product_number`, `gtin` | "Product number" / "GTIN" line |
| `brand`, `name`, `sub_type` | Page heading: brand, variant name, product family name |
| `description_text`, `description_html`, `description_links` | Description block under the heading |
| `technical_description` | "Technical description" tab, row by row, exactly as shown |
| `product_details_tabs` | Every tab under "Product details" (text, rows and HTML) |
| `variant_attributes` | Variant attributes used by the category filters (size, length, package quantity, …) |
| `technical_specs_api` | Non-empty raw technical spec values from the site's API (for QA) |
| `categories`, `package_quantity`, `package_type` | Catalog data |
| `related_products` | "Frequently bought together" and "Alternative products" sections |
| `disclaimer`, `approved_reference` | Footer disclaimer and approval code |

### Indications, Safety, and Warnings

The link usually redirects to the eLabeling site with a search built in (`…/healthcare-professionals.html#q=Imager`). The scraper runs the same search and checks each result's product code and GTIN lists against the product's variants:

- `match.method = first_result`: the first result lists the product (the expected case).
- `later_result_in_linked_search`: a lower result is the real match.
- `product_code_search`: the linked search did not list the product. A search by product code found it.
- `unverified_first_result`: nothing matched. The first result is kept and flagged with `verified: false` for review.

The matched result keeps every field the eLabeling result row shows. That includes all product codes and UDI-DIs (the full "Show All" lists), part number, effective date (US), literature type and document URL. The IFU PDF is not downloaded. Most products do not link to the eLabeling search. Their link goes straight to an ISW page on bostonscientific.com or to a brief-summary PDF. Then `type` is `web_page` or `pdf`, and `text` holds the full ISW text of that page or PDF. Other values: `broken_link` (the site's link returns 404), `empty_link` (the link has no URL), `adobe_document_cloud_viewer` (Adobe's online viewer, no text available). Products with no ISW link get an empty list.

Some products are still in the sitemap and the API, but the site shows its own 404 / error page for them. They are mostly old, EU-only or retired items that no category lists. They are left out of `products` and listed in the top-level `dead_pages` (product number + URL) instead.

## Delivered files

| Path | Content |
|---|---|
| `output/bsc_products.json` | Full nested catalog: 1,307 products, 6,886 variants, plus `dead_pages` |
| `output/bsc_products.csv` | Flat version, one row per product number (6,886 rows) |
| `output/images/<base product code>/` | Downloaded product images (largest rendition) |
| `output/discovery.json` | Discovered catalog entries (input of the scrape) |
| `output/full_run.log` | Log of the full run |
| `sample/` | Small JSON + CSV sample (3 products) that shows the format |

`output/` is not part of the git repository because of its size (about 540 MB). It is handed over separately.

## Setup

```bash
python -m venv .venv
.venv\Scripts\activate        # Windows  (source .venv/bin/activate on macOS/Linux)
pip install -r requirements.txt
```

You also need Google Chrome. Selenium finds a matching driver by itself.

## Usage

```bash
# 1. discovery: full catalog search + every category + sitemap  -> output/discovery.json
python bsc_scraper.py --discover

# 2. evenly spread sample (optional, for a quick test)
python bsc_scraper.py --sample 30 --workers 3
python flatten_to_csv.py output/bsc_products_sample.json

# full catalog (resumable: rerun the same command after an interruption)
python bsc_scraper.py --workers 3
python flatten_to_csv.py output/bsc_products.json

# specific products (base code or any variant code)
python bsc_scraper.py --codes 1197-01 M00550620 --out custom
```

Progress is checkpointed to `output/<name>.progress.jsonl`, so a rerun skips finished products. ISW lookups are cached in `output/isw_cache.json`. Images are saved to `output/images/<base product code>/`, and the JSON stores those paths relative to `output/`.

## Output

```json
{
  "total_products": 1,
  "total_variants": 2,
  "products": [{
    "base_product_code": "0000-00",
    "base_product_name": "Example Catheter",
    "breadcrumbs": [{"name": "Home", "url": "…"}, {"name": "Example category", "url": "…"}],
    "images": [{"url": "https://api-p1-ecommerce.bostonscientific.com/medias/…jpg?context=…",
                "local_path": "images/0000-00/1400Wx1400H-XXXXXXX-1.jpg"}],
    "indications_safety_warnings": [{
      "type": "elabeling_search", "search_query": "Example",
      "match": {"method": "first_result", "verified": true, "matched_product_codes": ["XXXXXXX"]},
      "result": {"product_names": ["Example™"], "literature_type": "Instructions for Use",
                 "product_codes": ["XXXXXXX", "…"], "udi_di_gtin": ["00000000000000", "…"],
                 "part_number": "00000000-01A", "effective_from_date": "2025-01-01",
                 "document_url": "https://www.bostonscientific.com/content/dam/elabeling/…pdf"}
    }],
    "variants": [{
      "product_number": "XXXXXXX", "gtin": "00000000000000",
      "name": "Example Catheter 5F x 65cm", "description_text": "…",
      "technical_description": [{"name": "Size (F)", "value": "5.0"}]
    }]
  }]
}
```

## Notes

- The storefront is an Angular single-page app on top of the SAP Commerce OCC API. Catalog data comes from the API. The breadcrumbs, dropdown and Product details tabs are read from the rendered page in headless Chrome, so they match what visitors see.
- Discovery combines three sources because each one misses products: the full catalog search, a search of every category in the category sitemap, and the product sitemap.
- The first API request for a product can take 20+ seconds while the server warms its cache. Use `--workers` to run several browsers in parallel.
- The site's robots.txt asks for a slow crawl rate. `--delay` sets the gap between API requests.
