#!/usr/bin/env python3
"""
Automatically sync Tianhao Su's publications from:
  1. Curated baseline catalog (data/publications.json, synced with Google Scholar),
  2. Public ORCID v3.0 API (0000-0003-3092-2535), and
  3. OpenAlex ORCID author index (graceful optional enrichment for newly indexed articles/preprints)
and update the <!-- ORCID-PUBS:START --> ... <!-- ORCID-PUBS:END --> block in README.md.
Zero third-party dependencies (uses Python standard library only).
"""

from __future__ import annotations
import datetime as dt
import html
import json
import re
import time
import urllib.request
from pathlib import Path

ORCID_ID = "0000-0003-3092-2535"
SCHOLAR_ID = "bsRniFcAAAAJ"
ORCID_API_URL = f"https://pub.orcid.org/v3.0/{ORCID_ID}/works"
OPENALEX_API_URL = (
    f"https://api.openalex.org/works?filter=authorships.author.orcid:{ORCID_ID},"
    "type:article|preprint|review|book-chapter&sort=publication_date:desc&per-page=100"
    "&select=doi,title,publication_year,publication_date,type,primary_location"
)
RECENT_MONTHS = 3
MIN_FEATURED_FALLBACK = 5


def fetch_json(url: str, headers: dict[str, str], retries: int = 3) -> dict:
    last_err: Exception | None = None
    for attempt in range(retries):
        try:
            req = urllib.request.Request(url, headers=headers)
            with urllib.request.urlopen(req, timeout=20) as resp:
                return json.loads(resp.read().decode("utf-8"))
        except Exception as exc:
            last_err = exc
            if attempt + 1 < retries:
                time.sleep(2 ** attempt)
    raise RuntimeError(f"Failed to fetch {url} after {retries} attempts: {last_err}")


def clean_title(raw_title: str) -> str:
    txt = html.unescape(raw_title or "").strip()
    txt = re.sub(r"\s*<(sub|sup)>\s*", r"<\1>", txt, flags=re.IGNORECASE)
    txt = re.sub(r"\s*</(sub|sup)>", r"</\1>", txt, flags=re.IGNORECASE)
    txt = re.sub(r"</(sub|sup)>\s+(?=[A-Z][a-z]?(?:[A-Z0-9<]|$))", r"</\1>", txt)
    txt = re.sub(r"\s+", " ", txt).strip()
    return txt


def norm_key(title: str) -> str:
    no_tags = re.sub(r"<[^>]+>", "", title or "")
    return re.sub(r"[^a-z0-9\u4e00-\u9fff]+", "", no_tags.lower())


def norm_doi(doi: str) -> str:
    d = (doi or "").strip().lower()
    d = re.sub(r"^https?://(dx\.)?doi\.org/", "", d)
    return d


def is_ignored_title(title: str) -> bool:
    t = title.lower().strip()
    return t.startswith("corrigendum") or t.startswith("erratum") or t.startswith("author response for")


def load_curated(repo_root: Path) -> list[dict]:
    path = repo_root / "data" / "publications.json"
    if not path.exists():
        return []
    raw = json.loads(path.read_text(encoding="utf-8"))
    out: list[dict] = []
    for idx, it in enumerate(raw):
        out.append({
            "title": clean_title(it.get("title", "")),
            "journal": (it.get("journal") or "Preprint").strip(),
            "year": int(it.get("year") or 0),
            "month": int(it.get("month") or 0),
            "doi": norm_doi(it.get("doi", "")),
            "url": (it.get("url") or "").strip(),
            "is_preprint": bool(it.get("is_preprint", False)),
            "source": "curated",
            "order": idx,
        })
    return out


def parse_orcid_works(data: dict) -> list[dict]:
    items: list[dict] = []
    for grp in data.get("group", []):
        summaries = grp.get("work-summary") or []
        if not summaries:
            continue
        ws = summaries[0]
        title = clean_title(((ws.get("title") or {}).get("title") or {}).get("value") or "")
        if not title or is_ignored_title(title):
            continue

        journal = html.unescape((ws.get("journal-title") or {}).get("value") or "").strip()
        pdate = ws.get("publication-date") or {}
        year = int(((pdate.get("year") or {}).get("value")) or 0)
        month_raw = ((pdate.get("month") or {}).get("value")) or "0"
        month = int(month_raw) if month_raw.isdigit() else 0

        doi = ""
        for eid in ((ws.get("external-ids") or {}).get("external-id") or []):
            if (eid.get("external-id-type") or "").lower() == "doi":
                doi = norm_doi(eid.get("external-id-value") or "")
                break

        if not journal:
            if "chemrxiv" in doi:
                journal = "ChemRxiv Preprint"
            elif "arxiv" in doi:
                m = re.search(r"arxiv\.([0-9.]+)", doi)
                journal = f"arXiv:{m.group(1)}" if m else "arXiv Preprint"
            elif "10.21203/rs." in doi:
                journal = "Research Square Preprint"
            else:
                journal = "Preprint"

        is_preprint = any(tag in journal.lower() for tag in ("preprint", "arxiv", "chemrxiv", "research square")) or ("ssrn" in doi)
        url = f"https://doi.org/{doi}" if doi else ((ws.get("url") or {}).get("value") or "").strip()

        items.append({
            "title": title,
            "journal": journal,
            "year": year,
            "month": month,
            "doi": doi,
            "url": url,
            "is_preprint": is_preprint,
            "source": "orcid",
            "order": 9999,
        })
    return items


def parse_openalex_works(data: dict) -> list[dict]:
    items: list[dict] = []
    for w in data.get("results", []):
        title = clean_title(w.get("title") or "")
        if not title or is_ignored_title(title):
            continue
        wtype = (w.get("type") or "").lower()
        if wtype in ("dataset", "erratum", "peer-review", "software", "paratext"):
            continue

        doi = norm_doi(w.get("doi") or "")
        loc = w.get("primary_location") or {}
        src = html.unescape(((loc.get("source") or {}).get("display_name")) or "").strip()
        pdate = (w.get("publication_date") or "").strip()
        year = int(w.get("publication_year") or 0)
        month = 0
        m = re.match(r"(\d{4})-(\d{2})", pdate)
        if m:
            year = int(m.group(1))
            month = int(m.group(2))

        is_preprint = (wtype == "preprint") or any(k in src.lower() for k in ("arxiv", "research square", "chemrxiv", "ssrn", "biorxiv"))
        url = f"https://doi.org/{doi}" if doi else ""
        if "arxiv" in doi:
            am = re.search(r"arxiv\.([0-9.]+)", doi)
            if am:
                src = f"arXiv:{am.group(1)}"
                url = f"https://arxiv.org/abs/{am.group(1)}"
        elif src.lower() == "research square":
            src = "Research Square Preprint"
        elif not src:
            src = "Preprint" if is_preprint else "Journal Article"

        items.append({
            "title": title,
            "journal": src,
            "year": year,
            "month": month,
            "doi": doi,
            "url": url,
            "is_preprint": is_preprint,
            "source": "openalex",
            "order": 9999,
        })
    return items


def merge_works(curated: list[dict], live_lists: list[list[dict]]) -> list[dict]:
    by_key: dict[str, dict] = {}
    doi_to_key: dict[str, str] = {}

    def register(entry: dict) -> None:
        key = norm_key(entry["title"])
        doi = entry["doi"]
        if doi and doi in doi_to_key:
            key = doi_to_key[doi]
        prev = by_key.get(key)
        if prev is None:
            by_key[key] = entry
            if doi:
                doi_to_key[doi] = key
            return

        # Upgrade preprint -> peer-reviewed journal article when live API discovers publication
        if prev["is_preprint"] and not entry["is_preprint"]:
            entry["order"] = prev["order"]
            by_key[key] = entry
            if doi:
                doi_to_key[doi] = key
        # Preserve curated entry metadata when both are same publication tier
        elif prev["source"] == "curated":
            if not prev["doi"] and doi:
                prev["doi"] = doi
                if not prev["url"]:
                    prev["url"] = f"https://doi.org/{doi}"
                doi_to_key[doi] = key
        elif prev["is_preprint"] == entry["is_preprint"] and (entry["year"], entry["month"]) > (prev["year"], prev["month"]):
            by_key[key] = entry
            if doi:
                doi_to_key[doi] = key

    for item in curated:
        register(item)
    for lst in live_lists:
        for item in lst:
            register(item)

    items = list(by_key.values())
    items.sort(key=lambda x: (x["year"], x["month"], -x["order"]), reverse=True)
    return items


def format_entry(item: dict) -> str:
    yr_str = f"{item['year']}.{item['month']:02d}" if item["month"] else f"{item['year']}"
    href = item["url"] or (f"https://doi.org/{item['doi']}" if item["doi"] else "")
    title_md = f"[**{item['title']}**]({href})" if href else f"**{item['title']}**"
    return f"- `{yr_str}` · {title_md} — *{item['journal']}*"


def recent_cutoff_ym(months: int = RECENT_MONTHS) -> tuple[int, int]:
    # Use UTC+8 (CST) calendar date to compute the inclusive rolling N-month window
    today = (dt.datetime.now(dt.timezone.utc) + dt.timedelta(hours=8)).date()
    total_m = today.year * 12 + (today.month - 1) - (months - 1)
    return (total_m // 12, total_m % 12 + 1)


def build_markdown_block(items: list[dict]) -> str:
    cutoff_y, cutoff_m = recent_cutoff_ym(RECENT_MONTHS)
    featured = [
        it for it in items
        if (it["year"], it["month"] or 12) >= (cutoff_y, cutoff_m)
    ]
    used_window = True
    if not featured:
        featured = items[:MIN_FEATURED_FALLBACK]
        used_window = False
    featured_ids = {id(it) for it in featured}
    older = [it for it in items if id(it) not in featured_ids]

    lines = [format_entry(it) for it in featured]
    if older:
        lines.append("")
        lines.append(
            f"<details>\n<summary><b>📚 View Earlier Publications ({len(older)} more · Sci. China Chem., npj Comput. Mater., Commun. Phys., PRB, APL, ...)</b></summary>\n"
        )
        for it in older:
            lines.append(format_entry(it))
        lines.append("\n</details>")

    lines.append("")
    window_note = f"Showing last {RECENT_MONTHS} months (<b>{len(featured)}</b>) · " if used_window else ""
    lines.append(
        f"<sub>🔄 {window_note}Synced with <a href=\"https://scholar.google.com/citations?user={SCHOLAR_ID}\">Google Scholar</a> "
        f"&amp; <a href=\"https://orcid.org/{ORCID_ID}\">ORCID ({ORCID_ID})</a> · Total publications: <b>{len(items)}</b></sub>"
    )
    return "\n".join(lines)


def main() -> None:
    repo_root = Path(__file__).resolve().parent.parent
    readme_path = repo_root / "README.md"
    readme_text = readme_path.read_text(encoding="utf-8")

    start_tag = "<!-- ORCID-PUBS:START -->"
    end_tag = "<!-- ORCID-PUBS:END -->"
    if start_tag not in readme_text or end_tag not in readme_text:
        print("Publications section is currently commented out/hidden in README.md; skipping sync.")
        return

    curated = load_curated(repo_root)
    live_lists: list[list[dict]] = []

    try:
        orcid_raw = fetch_json(
            ORCID_API_URL,
            {
                "Accept": "application/json",
                "User-Agent": "SuthPhy2Ai-GitHub-Profile-Sync/2.0 (https://github.com/SuthPhy2Ai)",
            },
        )
        live_lists.append(parse_orcid_works(orcid_raw))
    except Exception as exc:
        print(f"Warning: ORCID sync skipped ({exc})")

    try:
        oa_raw = fetch_json(
            OPENALEX_API_URL,
            {"User-Agent": "SuthPhy2Ai-GitHub-Profile-Sync/2.0 (mailto:thsu0407@gmail.com)"},
            retries=2,
        )
        live_lists.append(parse_openalex_works(oa_raw))
    except Exception as exc:
        print(f"Warning: OpenAlex sync skipped ({exc})")

    works = merge_works(curated, live_lists)
    md_block = build_markdown_block(works)

    pattern = re.compile(
        re.escape(start_tag) + r".*?" + re.escape(end_tag),
        flags=re.DOTALL,
    )
    updated = pattern.sub(f"{start_tag}\n{md_block}\n{end_tag}", readme_text)

    if updated != readme_text:
        readme_path.write_text(updated, encoding="utf-8")
        print(f"Updated README.md with {len(works)} publications.")
    else:
        print(f"README.md already up-to-date ({len(works)} publications).")


if __name__ == "__main__":
    main()
