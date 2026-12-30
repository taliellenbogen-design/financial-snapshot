from fastapi import FastAPI, HTTPException, Request
from fastapi.middleware.cors import CORSMiddleware
from pydantic import BaseModel
import anthropic
import httpx
import requests
import os
import html
import json
import math
import re
import time
from datetime import date
from pathlib import Path
import yfinance as yf
import pandas as pd
from dotenv import load_dotenv

load_dotenv()

# ── Config ──────────────────────────────────────────────────────────────────
ANTHROPIC_API_KEY = os.getenv("ANTHROPIC_API_KEY")
CLAUDE_MODEL      = os.getenv("CLAUDE_MODEL", "claude-haiku-4-5")
FRONTEND_URL      = os.getenv("FRONTEND_URL", "http://localhost:5173")
FMP_API_KEY       = os.getenv("FMP_API_KEY")

SEC_HEADERS = {
    "User-Agent": "FinancialSnapshot/1.0 (research tool; contact: research@financialsnapshot.app)",
    "Accept-Encoding": "gzip, deflate",
}

# ── App ──────────────────────────────────────────────────────────────────────
app = FastAPI(title="Financial Snapshot API")

app.add_middleware(
    CORSMiddleware,
    allow_origins=[
        FRONTEND_URL,
        "http://localhost:5173",
        "http://localhost:3000",
        "https://financial-snapshot-frontend.onrender.com",
    ],
    allow_credentials=True,
    allow_methods=["*"],
    allow_headers=["*"],
)

class AnalyzeRequest(BaseModel):
    domain: str

# ── Simple rate limiter (max 5 requests per IP per minute) ───────────────────
_rate_store: dict[str, list[float]] = {}
RATE_LIMIT   = 5    # max requests
RATE_WINDOW  = 60   # seconds

def check_rate_limit(ip: str):
    now  = time.time()
    hits = [t for t in _rate_store.get(ip, []) if now - t < RATE_WINDOW]
    if len(hits) >= RATE_LIMIT:
        raise HTTPException(429, "Too many requests — please wait a minute.")
    hits.append(now)
    _rate_store[ip] = hits

# ── Saved example results ─────────────────────────────────────────────────────
EXAMPLES_DIR = Path(__file__).resolve().parent / "examples"

def load_example(domain: str) -> dict | None:
    """Saved result for one of the example companies, or None (= do a live run)."""
    key = re.sub(r"^https?://", "", domain.strip().lower())
    key = re.sub(r"^www\.", "", key).split("/")[0]
    if "." not in key:
        key += ".com"
    if not re.fullmatch(r"[a-z0-9.-]+", key):
        return None
    path = EXAMPLES_DIR / f"{key}.json"
    if not path.is_file():
        return None
    try:
        saved  = json.loads(path.read_text(encoding="utf-8"))
        result = saved["result"]
        date.fromisoformat(saved["as_of"])
        if not (result["company"]["name"] and result["metrics"] and result["highlights"]):
            raise ValueError("incomplete result")
        return {**result, "as_of": saved["as_of"]}
    except Exception as e:
        print(f"[EXAMPLE] {path.name} unusable, running live: {e!r}")
        return None

# ── Helpers ───────────────────────────────────────────────────────────────────
def extract_company_name(domain: str) -> str:
    name = domain.lower().strip()
    for prefix in ("https://", "http://", "www."):
        if name.startswith(prefix):
            name = name[len(prefix):]
    return name.split(".")[0]

def safe_val(series, key) -> float | None:
    """Value from a statement column. None = missing; a genuine 0 stays 0."""
    if series is None:
        return None
    try:
        val = series.loc[key]
        return float(val) if not pd.isna(val) else None
    except (KeyError, TypeError, ValueError):
        return None

def get_revenue(series) -> float | None:
    """Total revenue. Yahoo often omits the "Total Revenue" row, so rebuild it."""
    total = safe_val(series, "Total Revenue")
    if total is not None:
        return total
    gross, cost = safe_val(series, "Gross Profit"), safe_val(series, "Cost Of Revenue")
    if gross is not None and cost is not None:
        return gross + cost
    return safe_val(series, "Operating Revenue")

def first_num(*values) -> float | None:
    """First usable number, or None. Keeps a genuine 0."""
    for v in values:
        try:
            if v is not None and not pd.isna(v):
                return float(v)
        except (TypeError, ValueError):
            continue
    return None

def pct(part, whole) -> float | None:
    """part as a % of whole; None when either is missing or whole is not positive."""
    if part is None or whole is None or whole <= 0:
        return None
    return round(part / whole * 100, 1)

def quarters_back(cols, n: int) -> list:
    """The latest n quarters, newest first, as (date, column or None if Yahoo skipped it)."""
    latest, out = pd.Timestamp(cols[0]), []
    for i in range(n):
        target = latest - pd.DateOffset(months=3 * i)
        match  = next((c for c in cols if abs((pd.Timestamp(c) - target).days) <= 20), None)
        out.append((target if match is None else match, match))
    return out

def trim_empty(rows: list) -> list:
    """Drop leading/trailing rows with no figures; keep gaps in the middle."""
    has = [i for i, r in enumerate(rows) if any(v is not None for k, v in r.items() if k != "period")]
    return rows[has[0]:has[-1] + 1] if has else []

def yoy(current, previous):
    if current is not None and previous:
        return round(((current - previous) / abs(previous)) * 100, 1)
    return None

def fmt(n) -> str:
    if n is None: return "N/A"
    n = float(n)
    a = abs(n)
    if a >= 1e12: return f"${n/1e12:.2f}T"
    if a >= 1e9:  return f"${n/1e9:.2f}B"
    if a >= 1e6:  return f"${n/1e6:.1f}M"
    return f"${n:,.0f}"

def quarter_label(dt) -> str:
    try:
        ts = pd.Timestamp(dt)
        q = (ts.month - 1) // 3 + 1
        return f"Q{q} {ts.year}"
    except Exception:
        return str(dt)[:7]

# ── SEC EDGAR helpers ─────────────────────────────────────────────────────────
async def get_cik(ticker: str) -> str | None:
    """Map ticker symbol → CIK number via SEC EDGAR."""
    try:
        async with httpx.AsyncClient(timeout=10.0) as client:
            r = await client.get(
                "https://www.sec.gov/files/company_tickers.json",
                headers=SEC_HEADERS
            )
            if r.status_code == 200:
                for entry in r.json().values():
                    if entry.get("ticker", "").upper() == ticker.upper():
                        return str(entry["cik_str"])
    except Exception as e:
        print(f"[SEC CIK] {e}")
    return None

def strip_html(html: str) -> str:
    """Strip HTML tags and clean up whitespace."""
    html = re.sub(r'<(script|style)[^>]*>[\s\S]*?</(script|style)>', '', html, flags=re.IGNORECASE)
    html = re.sub(r'<[^>]+>', ' ', html)
    html = (html
        .replace('&amp;', '&').replace('&lt;', '<').replace('&gt;', '>')
        .replace('&nbsp;', ' ').replace('&#160;', ' ')
        .replace('&ldquo;', '"').replace('&rdquo;', '"')
        .replace('&lsquo;', "'").replace('&rsquo;', "'")
        .replace('&mdash;', '—').replace('&ndash;', '–')
        .replace('&#8217;', "'").replace('&#8216;', "'")
        .replace('’', "'").replace('‘', "'")   # curly → straight apostrophe
    )
    html = re.sub(r'[ \t]{2,}', ' ', html)
    html = re.sub(r'\n{3,}', '\n\n', html)
    return html.strip()

def extract_mda(text: str) -> str:
    """Extract MD&A section — body section only, not TOC entry."""
    text_lower = text.lower()

    end_markers = [
        "item 3.", "item\xa03.", "item 3 –", "item 3—",
        "quantitative and qualitative disclosures about market risk",
    ]

    def nearest_end(start_pos: int) -> int:
        """Closest end marker after start_pos (no minimum gap)."""
        end = len(text)
        for m in end_markers:
            p = text_lower.find(m, start_pos)
            if p != -1 and p < end:
                end = p
        return end

    def find_end(start_pos: int, min_gap: int = 1000) -> int:
        """Find end marker at least min_gap chars after start_pos."""
        end = len(text)
        for m in end_markers:
            p = text_lower.find(m, start_pos + min_gap)
            if p != -1 and p < end:
                end = p
        return end

    # ── Strategy 1: ALL-CAPS section heading ─────────────────────────────────
    # In iXBRL 10-Qs the body heading is ALL CAPS; TOC is mixed case.
    # strip_html() already normalized curly apostrophes → straight.
    for phrase in [
        "MANAGEMENT'S DISCUSSION AND ANALYSIS",
        "MANAGEMENT’S DISCUSSION AND ANALYSIS",  # safety fallback
    ]:
        pos = text.find(phrase)
        if pos != -1:
            end_pos = find_end(pos, min_gap=1000)
            section = text[pos:end_pos]
            if len(section) >= 1000:
                print(f"[SEC] MD&A via ALL-CAPS heading: {len(section)} chars at pos {pos}")
                return section[:14000]

    # ── Strategy 2: TOC-aware Item 2 search ──────────────────────────────────
    start_markers = [
        "item 2.", "item\xa02.", "item 2 –", "item 2—",
        "management's discussion and analysis",
        "management's discussion",
    ]

    all_starts = []
    for m in start_markers:
        scan = 0
        while True:
            found = text_lower.find(m, scan)
            if found == -1:
                break
            all_starts.append(found)
            scan = found + 1

    if not all_starts:
        print("[SEC] No MD&A markers found")
        return text[:10000]

    all_starts = sorted(set(all_starts))

    # TOC entries have their paired end marker within ~1000 chars → skip them
    body_starts = [
        sp for sp in all_starts
        if (nearest_end(sp) - sp) > 1000
    ]
    if not body_starts:
        body_starts = all_starts  # nothing qualified — use all

    # Among body candidates pick the one with the most content
    best_start, best_len = body_starts[0], 0
    for sp in body_starts:
        ep = find_end(sp, min_gap=1000)
        length = ep - sp
        if length > best_len:
            best_len = length
            best_start = sp

    end_pos = find_end(best_start, min_gap=1000)
    section = text[best_start:end_pos]
    print(f"[SEC] MD&A section: {len(section)} chars at pos {best_start}")

    if len(section) >= 500:
        return section[:14000]

    print("[SEC] Section still short — falling back")
    return text[:10000]

async def _find_10q_htm(
    client: httpx.AsyncClient, cik: str, acc_no_nodash: str,
    acc_no_dashed: str, primary_doc: str
) -> str | None:
    """
    Return the URL of the best HTML document for a 10-Q filing.
    Tries primaryDocument first; if that's empty, scans the filing index
    JSON for the largest .htm file (the full iXBRL report).
    """
    base_url    = f"https://www.sec.gov/Archives/edgar/data/{cik}/{acc_no_nodash}"
    primary_url = f"{base_url}/{primary_doc}"

    # ── Quick pre-check: is primaryDocument the actual report? ────────────────
    # HEAD request to get Content-Length without downloading the full file
    try:
        head_r = await client.head(primary_url, headers=SEC_HEADERS, timeout=15.0)
        content_len = int(head_r.headers.get("content-length", 0))
        print(f"[SEC] Primary doc HEAD: status={head_r.status_code}, size={content_len:,} bytes")
        if head_r.status_code == 200 and content_len > 50_000:
            # Large enough to likely contain a full 10-Q — use it
            return primary_url
    except Exception as e:
        print(f"[SEC] HEAD check error: {e}")
        return primary_url   # can't check — proceed with primary

    # ── Scan filing index for the largest .htm ────────────────────────────────
    # EDGAR hosts a JSON directory listing at: {acc_no_dashed}-index.json
    index_url = f"{base_url}/{acc_no_dashed}-index.json"
    try:
        idx_r = await client.get(index_url, headers=SEC_HEADERS, timeout=15.0)
        if idx_r.status_code == 200:
            files = idx_r.json().get("directory", {}).get("item", [])
            htm_files = [
                f for f in files
                if isinstance(f, dict)
                and f.get("name", "").lower().endswith((".htm", ".html"))
                and not re.search(r"ex[-_]?\d", f.get("name", "").lower())  # skip exhibits
            ]
            if htm_files:
                best = max(htm_files, key=lambda f: int(f.get("size", 0) or 0))
                best_url = f"{base_url}/{best['name']}"
                print(f"[SEC] Best HTM from index: {best['name']} ({best.get('size')} bytes) → {best_url}")
                return best_url
            else:
                print(f"[SEC] No .htm files found in index")
    except Exception as e:
        print(f"[SEC] Index scan error: {e}")

    return primary_url   # fallback


async def fetch_10q_mda(ticker: str) -> tuple[str, float | None] | None:
    """MD&A text of the latest 10-Q on SEC EDGAR, and the unit its tables use (1e6 = "in millions")."""
    cik = await get_cik(ticker)
    if not cik:
        print(f"[SEC] CIK not found for {ticker}")
        return None

    padded_cik = str(int(cik)).zfill(10)

    try:
        async with httpx.AsyncClient(timeout=60.0) as client:
            # Get filing submissions list
            subs_r = await client.get(
                f"https://data.sec.gov/submissions/CIK{padded_cik}.json",
                headers=SEC_HEADERS,
                timeout=20.0,
            )
            if subs_r.status_code != 200:
                print(f"[SEC] submissions.json status={subs_r.status_code} for CIK {padded_cik}")
                return None

            subs   = subs_r.json()
            recent = subs.get("filings", {}).get("recent", {})

            forms        = recent.get("form", [])
            accs         = recent.get("accessionNumber", [])
            primary_docs = recent.get("primaryDocument", [])

            print(f"[SEC] CIK={cik} ({padded_cik}) — scanning {len(forms)} recent filings for 10-Q")

            # Find latest 10-Q
            for i, form in enumerate(forms):
                if form != "10-Q":
                    continue

                acc_dashed  = accs[i]                   # e.g. "0001018724-24-000037"
                acc_nodash  = acc_dashed.replace("-", "")  # e.g. "000101872424000037"
                primary_doc = primary_docs[i] if i < len(primary_docs) else None
                if not primary_doc:
                    print(f"[SEC] No primaryDocument at index {i}")
                    continue

                print(f"[SEC] Found 10-Q: accession={acc_dashed}, primaryDoc={primary_doc}")

                doc_url = await _find_10q_htm(client, cik, acc_nodash, acc_dashed, primary_doc)
                if not doc_url:
                    continue

                # Request only the first 2MB — enough for any MD&A section
                dl_headers = {**SEC_HEADERS, "Range": "bytes=0-2097151"}
                try:
                    doc_r = await client.get(doc_url, headers=dl_headers, timeout=45.0)
                except httpx.TimeoutException:
                    print(f"[SEC] Timeout fetching {doc_url}")
                    continue

                if doc_r.status_code not in (200, 206):
                    print(f"[SEC] Got HTTP {doc_r.status_code} for {doc_url}")
                    continue

                raw   = doc_r.text
                clean = strip_html(raw)
                print(f"[SEC] Raw HTML: {len(raw):,} chars | Stripped: {len(clean):,} chars")

                if len(clean) < 500:
                    print(f"[SEC] Text too short after strip: {clean[:200]}")
                    continue

                mda = extract_mda(clean)
                print(f"[SEC] MD&A extracted: {len(mda):,} chars")

                # Fallback: if extraction is still too short, try 40-50% into the doc.
                # MD&A typically sits after the financial tables (40–65% of a 10-Q).
                if len(mda) < 1000 and len(clean) > 5000:
                    for pct in [0.40, 0.45, 0.50, 0.35]:
                        mid = int(len(clean) * pct)
                        candidate = clean[mid: mid + 14000]
                        if len(candidate) >= 1000:
                            mda = candidate
                            print(f"[SEC] Fallback at {int(pct*100)}%: {len(mda):,} chars from pos {mid}")
                            break

                return mda, filing_unit(clean, max(clean.find(mda[:300]), 0))

    except Exception as e:
        print(f"[SEC fetch] {e}")

    return None

def parse_highlights(raw: str) -> list:
    """Parse Claude's reply; raises ValueError unless it is 3 complete highlights."""
    items = json.loads(raw[raw.find("["):raw.rfind("]") + 1])
    if not isinstance(items, list) or len(items) != 3:
        raise ValueError("expected a list of 3 highlights")
    emojis = {"catalyst": "🟢", "risk": "🔴", "outlook": "🔮"}
    for h in items:
        if not isinstance(h, dict) or not all(
            isinstance(h.get(k), str) and h[k].strip() for k in ("type", "title", "text")
        ):
            raise ValueError("highlight without type/title/text")
        h.setdefault("label", h["type"].upper())
        h.setdefault("emoji", emojis.get(h["type"], ""))
    return items

# ── Number checker ────────────────────────────────────────────────────────────
# Plain code, no AI. A sentence written by Claude is shown only if every number in
# it matches a known figure or the filing text, at the right scale. When in doubt
# the sentence is dropped.
SCALES = {"thousand": 1e3, "k": 1e3, "million": 1e6, "m": 1e6, "mn": 1e6,
          "billion": 1e9, "b": 1e9, "bn": 1e9, "trillion": 1e12, "t": 1e12}
NUMBER_RE = re.compile(
    r"(?<![\w.,])(?P<neg>[-−]\s?(?=\$?\s?\d)|\(\s*(?=\$?\s?[\d.,]+\s*\)))?(?P<usd>\$\s?[-−]?)?\s?"
    r"(?P<num>\d{1,3}(?:,\d{3})+(?:\.\d+)?|\d+(?:\.\d+)?)"
    r"(?:(?P<pct>\s*\)?\s*%|[\s-]?percent(?:age points?)?\b|\s?cents\b)"
    r"|(?P<mult>\s?[x×](?!\w)|\s?times\b)"
    r"|[\s-]?(?P<scale>thousand|million|billion|trillion|bn|mn)\b|(?P<abbr>[KMBT])\b)?"
    r"(?P<usd2>\s+dollars\b)?", re.I)
UNIT_RE = re.compile(
    r"\([^()]{0,80}?\bin (?:U\.?S\.? )?(?:\$ ?)?(thousands|millions|billions)\b"
    r"|\b(?:dollars|amounts|tables?|expressed|presented|stated|reported) (?:are )?in (?:U\.?S\.? dollars in )?(thousands|millions|billions)\b", re.I)
NAMES_RE = re.compile(
    r"\b(?:10-[QK]|8-K|S&P 500|Fortune \d+|Dow 30|Russell \d+|Nasdaq[- ]100|401\(k\)|(?:Microsoft|Office) 365|24/7"
    r"|(?:FY|Q)\s?\d+|[A-Za-z]+-?\d+[A-Za-z]*|\d[GD])(?!\w)")
UP_RE   = r"(?:grew|grow(?:s|ing|th|n)?|r(?:o|i)se[ns]?|rising|up|jump(?:s|ed|ing)?|climb(?:s|ed|ing)?|increas(?:e|es|ed|ing)|higher|gain(?:s|ed|ing)?|surg(?:e|es|ed|ing)|soar(?:s|ed|ing)?|accelerat(?:es|ed|ing))"
DOWN_RE = r"(?:fell|fall(?:s|ing|en)?|drop(?:s|ped|ping)?|down|declin(?:e|es|ed|ing)|decreas(?:e|es|ed|ing)|shr(?:a|i|u)nk(?:s|ing)?|lower|slid|sank|slip(?:s|ped)?|cut|reduced|los(?:t|ing)|plung(?:e|es|ed|ing)|tumbl(?:e|es|ed|ing))"
QOQ_RE  = r"(?:from|vs\.?|versus|than|since|over|to) (?:the )?(?:last|previous|prior) quarter|quarter[- ](?:over|on)[- ]quarter|\bqoq\b"
YOY_RE  = r"year[- ](?:over|on)[- ]year|\byoy\b|(?:from|vs\.?|versus|than|since|over) (?:the )?(?:last|previous|prior|a) year|a year (?:ago|earlier)|same quarter last year"
CLAUSE_RE = re.compile(
    r"[.!?;:]+(?=\s|$)|\s[—–-]\s|—|,?\s*\b(?:while|but|despite|although|though|however|whereas|even as)\b|,\s+(?:and|with|as)\b", re.I)

REVENUE_L = r"\b(?:revenues?|sales|sold|sell(?:s|ing)?|top line)\b"
PROFIT_L  = r"(?<!gross )(?<!operating )\b(?:net income|net profits?|profits?|earn(?:s|ed|ings)?|bottom line|mak(?:es|ing) (?:\w+ )?money)\b(?! margins?)"

_ONES = "one two three four five six seven eight nine ten eleven twelve thirteen fourteen fifteen sixteen seventeen eighteen nineteen".split()
_TENS = "twenty thirty forty fifty sixty seventy eighty ninety".split()
WORD_NUMS = {**{w: i + 1 for i, w in enumerate(_ONES)}, **{w: (i + 2) * 10 for i, w in enumerate(_TENS)}}
WORD_NUM_RE = re.compile(
    r"\b(?:(" + "|".join(_TENS) + r")(?:[- ](" + "|".join(_ONES[:9]) + r"))?|(" + "|".join(_ONES) + r"))"
    r"(?=[\s-](?:hundred|thousand|million|billion|trillion|percent|times|dollars|cents)\b)", re.I)

def tidy_numbers(text: str) -> str:
    """Bring a sentence's numbers to one written form before reading them."""
    text = html.unescape(text).replace("\xa0", " ")
    text = WORD_NUM_RE.sub(lambda m: str(sum(WORD_NUMS[g.lower()] for g in m.groups() if g)), text)
    text = re.sub(r"(\d+) hundred\b", lambda m: str(int(m[1]) * 100), text, flags=re.I)
    text = re.sub(r"\ba (?=(?:million|billion|trillion)\b)", "1 ", text, flags=re.I)
    # Ranges: "2–3%" -> "2% to 3%", "$31.8–38.5B" -> "$31.8B to $38.5B"
    text = re.sub(r"(\d(?:\.\d+)?)\s?[–-]\s?(\d+(?:\.\d+)?)\s?%", r"\1% to \2%", text)
    text = re.sub(r"\$(\d+(?:\.\d+)?)\s?[–-]\s?\$?(\d+(?:\.\d+)?)(\s?(?:thousand|million|billion|trillion|[KMBT])\b)",
                  r"$\1\3 to $\2\3", text)
    return text

def read_numbers(text: str) -> list[dict]:
    """Every number in the text: value as written, scale, kind and position."""
    out = []
    for m in NUMBER_RE.finditer(text):
        word  = (m["scale"] or m["abbr"] or "").lower()
        digits = m["num"].replace(",", "")
        usd   = bool(m["usd"] or m["usd2"])
        kind  = "pct" if m["pct"] else "mult" if m["mult"] else "money" if usd or word else "plain"
        out.append({
            "x": float(digits), "decimals": len(digits.partition(".")[2]), "scale": SCALES.get(word),
            "kind": kind, "usd": usd, "comma": "," in m["num"],
            "neg": bool(m["neg"]) or bool(re.search(r"[-−]", m["usd"] or "")),
            "raw": m["num"], "start": m.start(), "end": m.end(),
        })
    return out

def number_fits(x: float, decimals: int, actual: float, before: str = "") -> bool:
    """x equals actual once rounded (or cut) to the decimals x was written with."""
    unit, diff = 10.0 ** -decimals, abs(actual) - x
    if -0.5 * unit - 1e-9 <= diff < unit - 1e-9:
        return True
    near = 0.03 * abs(actual)
    if re.search(r"\b(?:nearly|almost|close to|just under)\s*\W?$", before, re.I):
        return -near <= diff <= 0
    if re.search(r"\b(?:over|more than|above)\s*\W?$", before, re.I):
        return 0 <= diff <= near
    if re.search(r"\b(?:about|around|roughly|approximately)\s*\W?$", before, re.I):
        return abs(diff) <= near
    return False

_STOP = set("""this that with from than last year years quarter quarters month months million billion thousand trillion
    percent company their there they have been were what when over more most into about after before while during
    three nine ended first second third versus which will just only also very much many some other each every
    september october november december january february march april june july august""".split())
_SAME = {"buyba": "repur", "buyin": "repur", "sales": "reven", "profi": "incom", "earni": "incom", "spend": "expen",
         "spent": "expen", "costs": "cost", "staff": "emplo", "worke": "emplo", "borro": "debt"}

def topic_words(text: str, skip: set = frozenset()) -> set:
    """Meaningful words, shortened to 5 letters so 'repurchased' meets 'repurchases'."""
    stems = {w[:5] for w in re.findall(r"[a-z]{4,}", text.lower()) if w not in _STOP}
    if re.search(r"r&d\b", text, re.I):
        stems |= {"resea", "devel"}
    return {_SAME.get(s, s) for s in stems} - set(skip)

class Filing:
    """The filing excerpt as a source of verifiable numbers."""
    def __init__(self, text: str, unit: float | None = None):
        self.text = text = html.unescape(text).replace("\xa0", " ")
        marks = [(m.start(), SCALES[(m[1] or m[2]).lower()[:-1]]) for m in UNIT_RE.finditer(text)]
        self.tokens = []
        for n in read_numbers(text):
            before = text[max(0, n["start"] - 160):n["start"]]
            unit_here = next((u for p, u in reversed(marks) if p < n["start"]), unit)
            near = text[max(0, n["start"] - 4):n["start"]] + text[n["end"]:n["end"] + 4]
            in_table = bool(re.search(r"[$()—–\d%]", near)) or n["comma"]
            values = []
            if n["kind"] == "money" and n["scale"]:
                values = [n["x"] * n["scale"]]
            elif n["kind"] in ("money", "plain") and (n["usd"] or in_table) and unit_here:
                values = [n["x"] * unit_here]
            n["down"] = n["neg"] or bool(re.search(r"\([^()]*$", text[max(0, n["start"] - 3):n["start"]])) \
                or bool(re.search(DOWN_RE + r"(?:\W+\w+){0,3}\W*$", before[-60:], re.I))
            n["values"], n["label"] = values, before + " " + text[n["end"]:n["end"] + 70]
            self.tokens.append(n)
        years = re.findall(r"\b(20\d\d) (?:[A-Z][a-z]+ \d{1,2}, )?(20\d\d)\b", text)
        newest_first = sum(a > b for a, b in years) >= sum(a < b for a, b in years)
        self.changes = []      # % change between neighbouring table columns
        for a, b in zip(self.tokens, self.tokens[1:]):
            if a["values"] and b["values"] and b["start"] - a["end"] < 12 and a["values"][0] and b["values"][0]:
                new, old = (a, b) if newest_first else (b, a)
                self.changes.append(((new["values"][0] / old["values"][0] - 1) * 100, a["label"]))

def filing_unit(text: str, start: int) -> float | None:
    """Unit in force where an excerpt starts: the last one stated before it, else the document's only one."""
    marks = [(m.start(), SCALES[(m[1] or m[2]).lower()[:-1]]) for m in UNIT_RE.finditer(text)]
    earlier = [u for p, u in marks if p < start]
    if earlier:
        return earlier[-1]
    return marks[0][1] if len({u for _, u in marks}) == 1 else None

def direction(clause: str) -> int:
    up, down = re.search(rf"\b{UP_RE}\b", clause, re.I), re.search(rf"\b{DOWN_RE}\b", clause, re.I)
    return 0 if bool(up) == bool(down) else 1 if up else -1

def unverified(text: str, figures: list[dict], filing: Filing | None = None,
               context: str = "", skip: set = frozenset(), periods: str = "") -> str | None:
    """Why the text can't be shown, or None if every number and simple direction checks out."""
    text  = tidy_numbers(text)
    clean = NAMES_RE.sub(lambda m: " " * len(m[0]), text)
    source_text = (filing.text if filing else "") + " " + periods
    cuts = [0] + [m.end() for m in CLAUSE_RE.finditer(text)] + [len(text)]

    def clause_at(pos):
        i = max(k for k, c in enumerate(cuts[:-1]) if c <= pos)
        return text[cuts[i]:cuts[i + 1]]

    def labelled(clause):
        """Figures the clause is about; the whole text and title if it names none."""
        for scope in (clause, text, text + " " + context):
            hits = [f for f in figures if re.search(f["label"], scope, re.I)]
            if hits:
                return hits
        return []

    def in_figures(n, clause, before):
        kinds = {"money": ("money", "mult"), "pct": ("pct", "change"), "mult": ("mult",), "plain": ("count", "mult")}[n["kind"]]
        want  = {h for h, rx in (("qoq", QOQ_RE), ("yoy", YOY_RE)) if re.search(rx, clause, re.I)}
        sense = direction(clause)
        for f in labelled(clause):
            if f["kind"] not in kinds:
                continue
            if f.get("old") and f["old"] not in text and not re.search(
                    r"\b(?:from|between|last|previous|prior|earlier|ago|compared|peak|versus|quarters)\b", text, re.I):
                continue                                    # an older quarter passed off as the latest
            if not number_fits(n["x"], n["decimals"], f["value"] / (n["scale"] or 1), before):
                continue
            if f["kind"] == "change":
                if want and f["horizon"] not in want:
                    continue
                if (n["neg"] or sense < 0) and f["value"] > 0 or not n["neg"] and sense > 0 and f["value"] < 0:
                    continue
                if not n["neg"] and not sense and f["value"] < 0:
                    continue
            elif f["kind"] in ("money", "pct") and f["value"] < 0 and not n["neg"] and not re.search(
                    r"negative|burn|spent more|loss|losing|lost|deficit|outflow|in the red", clause, re.I):
                continue
            elif f["kind"] == "money" and f["value"] > 0 and (n["neg"] or re.search(r"\bnegative\b", clause, re.I)):
                continue
            return True
        return False

    def in_filing(n, clause, before):
        if not filing:
            return False
        words = topic_words(clause, skip)
        if len(words) < 2:
            words = topic_words(text + " " + context, skip)
        overlap = lambda label: len(words & topic_words(label))
        if n["kind"] == "pct":
            m = re.search(rf"\b({UP_RE}|({DOWN_RE}))(?: by)?(?: (?:nearly|almost|about|over|more than|around|roughly))?\s*$", before, re.I)
            sign = 0 if not m else -1 if m[2] else 1
            if n["neg"]:
                sign = -1
            for t in filing.tokens:
                if t["kind"] == "pct" and number_fits(n["x"], n["decimals"], t["x"], before) and overlap(t["label"]) \
                        and (not sign or (sign < 0) == t["down"]):
                    return True
            return bool(sign) and any(
                (c > 0) == (sign > 0) and number_fits(n["x"], n["decimals"], c, before) and overlap(label)
                for c, label in filing.changes)
        if n["kind"] == "money" and not n["scale"]:         # e.g. "$0.51 per share"
            return any(t["usd"] and not t["scale"] and t["x"] == n["x"] and t["decimals"] and overlap(t["label"])
                       for t in filing.tokens) and "share" in text.lower()
        if n["kind"] == "money":
            best = lambda factor: max((overlap(t["label"]) for t in filing.tokens for v in t["values"]
                                       if number_fits(n["x"], n["decimals"], v * factor / n["scale"], before)), default=0)
            here = best(1)                                  # must beat the same digits at a 1,000x other scale
            return here > 0 and here > max(best(1e3), best(1e-3))
        if n["kind"] == "plain":
            prev = re.search(r"(\w+)\s*$", before)
            phrase = rf"\b{re.escape(prev[1])} {re.escape(n['raw'])}(?![\d,.]*\d)" if prev else None
            return bool(phrase and re.search(phrase, filing.text, re.I)) or any(
                t["kind"] == "plain" and t["raw"] == n["raw"] and overlap(t["label"]) >= 2 for t in filing.tokens)
        return False

    for n in read_numbers(clean):
        clause, before, after = clause_at(n["start"]), text[:n["start"]], text[n["end"]:]
        if n["kind"] == "plain":
            if re.fullmatch(r"(?:19|20)\d\d", n["raw"]):
                if n["raw"] in source_text:
                    continue
                return f"year {n['raw']}"
            if re.match(r"[\s-]months?\b", after) and n["x"] in (3, 6, 9, 12):
                continue
            if re.match(r"[\s-]quarters?\b", after) and n["x"] <= 6:
                continue
        if not (in_figures(n, clause, before) or in_filing(n, clause, before)):
            return f"number {text[n['start']:n['end']].strip()}"

    # Size words that are really numbers
    for m in re.finditer(r"\b(?:(nearly|almost|about|roughly|more than|over) )?(doubl|tripl|quadrupl|halv)(?:ed|ing|es?)\b", text, re.I):
        goal = {"doubl": 100, "tripl": 200, "quadrupl": 300, "halv": -50}[m[2].lower()]
        low, high = goal - abs(goal) * .1, goal + abs(goal) * .2
        if goal > 0 and (m[1] or "").lower() in ("nearly", "almost"):
            low, high = goal * .8, goal
        elif goal > 0 and (m[1] or "").lower() in ("more than", "over"):
            low, high = goal, goal * 1.5
        clause = clause_at(m.start())
        words  = topic_words(clause, skip)
        known  = [f["value"] for f in labelled(clause) if f["kind"] == "change"]
        known += [c for c, label in (filing.changes if filing else []) if words & topic_words(label)]
        if not any(low <= c <= high for c in known):
            return f"'{m[0]}'"
    m = re.search(r"\b(?:half|(?:a|one|two)[- ](?:third|quarter|fifth)s?) (?:of|the)\b|\btwice\b", text, re.I)
    if m and not re.search(r"half of (?:the|this) year", text, re.I):
        return f"'{m[0]}'"

    # "from A to B" must move the way the sentence says
    for m in re.finditer(r"\bfrom (\S+(?: (?:thousand|million|billion|trillion))?) to (?=(\S+(?: (?:thousand|million|billion|trillion))?))", text, re.I):
        a, b = read_numbers(m[1]), read_numbers(m[2])
        if a and b and a[0]["kind"] == b[0]["kind"]:
            va, vb = (n[0]["x"] * (n[0]["scale"] or 1) * (-1 if n[0]["neg"] else 1) for n in (a, b))
            if direction(clause_at(m.start())) * (vb - va) < 0:
                return "direction of a from-to change"

    # "Revenue fell" when every known change says it rose, and the reverse
    for i in range(len(cuts) - 1):
        clause = text[cuts[i]:cuts[i + 1]]
        if re.search(r"\b(?:if|could|may|might|will|would|whether|can|should|next|watch|expects?|months?)\b", clause, re.I):
            continue
        for label in (REVENUE_L, PROFIT_L):
            m = re.search(rf"(?P<own>\w+ )?(?:{label})\W+(?:\w+\W+){{0,2}}?(?:(?P<up>{UP_RE})|(?P<down>{DOWN_RE}))\b", clause, re.I)
            if not m:
                continue
            own = (m["own"] or "").strip().lower()
            if filing and own and own not in ("total", "overall", "company", "net", "and", "the", "its", "quarterly") and own[:5] not in skip:
                continue                                    # a segment such as "iPhone sales", not the company
            known = [f["value"] for f in figures if f["kind"] == "change" and f["label"] == label]
            if known and all((v < 0) if m["up"] else (v > 0) for v in known):
                return f"direction of '{m[0].strip()}'"
    return None

def keep_verified(items: list, figures: list[dict], filing: Filing | None = None,
                  skip: set = frozenset(), periods: str = "") -> list:
    """The items whose title and text both pass the checker."""
    kept = []
    for it in items:
        title, body = it.get("title", ""), it.get("text", "")
        why = unverified(body, figures, filing, title, skip, periods) or unverified(title, figures, filing, body, skip, periods)
        if why:
            print(f"[CHECK] dropped, unverified {why}: {title} | {body}")
        else:
            kept.append(it)
    return kept

def check_sec_insights(result, figures, filing, skip=frozenset(), periods="") -> dict | None:
    """Verified SEC insights only; None (section hidden) when none are left."""
    if not isinstance(result, dict) or not isinstance(result.get("insights"), list):
        return None
    items = [i for i in result["insights"] if isinstance(i, dict) and isinstance(i.get("title"), str) and isinstance(i.get("text"), str)]
    kept  = keep_verified(items, figures, filing, skip, periods)
    if not kept:
        return None
    headline = result.get("headline") if isinstance(result.get("headline"), str) else ""
    why = headline and unverified(headline, figures, filing, " ".join(i["text"] for i in kept), skip, periods)
    if why:
        print(f"[CHECK] headline dropped, unverified {why}: {headline}")
    return {**result, "headline": "" if why else headline, "insights": kept}

def known_figures(metrics: dict, trend: list, margin_trend: list, qoq_rev, qoq_ni, employees=None) -> list[dict]:
    """The structured figures (and simple derived ones) a sentence may quote."""
    m, figs = metrics, []
    def add(name, kind, value, label, **extra):
        if value is not None:
            figs.append({"name": name, "kind": kind, "value": float(value), "label": label, **extra})
    margin_l = r"\bmargins?\b|\bkeeps?\b|each dollar|every dollar|every \$1|\bcents\b"
    add("Revenue", "money", m["revenue"], REVENUE_L)
    add("Net income", "money", m["net_income"], PROFIT_L)
    add("Revenue change vs same quarter last year", "change", m["revenue_yoy"], REVENUE_L, horizon="yoy")
    add("Revenue change vs previous quarter", "change", qoq_rev, REVENUE_L, horizon="qoq")
    add("Net income change vs same quarter last year", "change", m["net_income_yoy"], PROFIT_L, horizon="yoy")
    add("Net income change vs previous quarter", "change", qoq_ni, PROFIT_L, horizon="qoq")
    add("Gross margin", "pct", m["gross_margin"], margin_l + r"|\bgross\b")
    add("Net margin", "pct", m["net_margin"], margin_l + "|" + PROFIT_L)
    add("Free cash flow", "money", m["free_cash_flow"], r"\bcash\b")
    add("EBITDA", "money", m["ebitda"], r"\bebitda\b")
    add("Market cap", "money", m["market_cap"], r"market (?:cap|value)|\bworth\b|\bvalu(?:e|ed|ation)\b")
    add("Share price", "money", m["current_price"], r"\bstock\b|share price|\bshares?\b")
    add("EPS", "money", m["eps"], r"per share|\beps\b|(?:each|a) share")
    add("P/E ratio", "mult", m["pe_ratio"], r"earnings|\bearns?\b|\bp/e\b|\binvestors\b|\bstock\b|every dollar|every \$1")
    try:
        add("Employees", "count", str(employees).replace(",", "") if employees else None, r"employees|\bstaff\b|\bpeople\b|workforce")
    except ValueError:
        pass
    for q in trend[:-1]:
        add(f"Revenue {q['period']}", "money", q["revenue"], REVENUE_L, old=q["period"])
        add(f"Net income {q['period']}", "money", q["netIncome"], PROFIT_L, old=q["period"])
        add(f"Gross profit {q['period']}", "money", q["grossProfit"], r"gross profit", old=q["period"])
    if trend:
        add("Gross profit", "money", trend[-1]["grossProfit"], r"gross profit")
    for q in margin_trend:
        old = {} if q is margin_trend[-1] else {"old": q["period"]}
        add(f"Gross margin {q['period']}", "pct", q["grossMargin"], margin_l + r"|\bgross\b", **old)
        add(f"Operating margin {q['period']}", "pct", q["operatingMargin"], r"operating", **old)
        add(f"Net margin {q['period']}", "pct", q["netMargin"], margin_l, **old)
    return figs

def write_units(text: str, unit: float | None) -> str:
    """Rewrite table amounts such as "$ 29,089" as "$29.1 billion" before Claude reads them."""
    filing = Filing(text, unit)
    out, last = [], 0
    for t in filing.tokens:
        if t["usd"] and t["kind"] == "money" and not t["scale"] and t["values"] and not t["neg"] \
                and not re.match(r"\s*(?:per|par)\b", filing.text[t["end"]:t["end"] + 6]) and not (t["decimals"] and t["x"] < 1000):
            v = t["values"][0]
            name, size = next(((n, s) for n, s in (("trillion", 1e12), ("billion", 1e9), ("million", 1e6)) if v >= s), ("", 1))
            digits = max(0, 2 - int(_log10(v / size))) if v else 0
            out += [filing.text[last:t["start"]], f"${v / size:,.{digits}f} {name}".rstrip()]
            last = t["end"]
    return "".join(out) + filing.text[last:]

def _log10(v: float) -> float:
    return math.log10(v) if v >= 1 else 0

# ── Claude calls ──────────────────────────────────────────────────────────────
def get_highlights(data: str) -> list:
    """3 plain-language highlights, or [] if Claude fails twice. Never made-up text."""
    prompt = f"""Write 3 short business highlights for someone in sales or business development.

WHO IS READING THIS:
Someone smart who reads the news — but has never studied finance.
They understand: sales going up is good, profit matters, debt can be risky.
They don't know financial instruments or accounting terms.

HOW TO WRITE:
Speak like a knowledgeable colleague, not an analyst.
Use only common, everyday words — the kind you'd text a friend.
No unusual vocabulary, metaphors, or idioms. Simple and direct.
Before every sentence ask: "Would a non-native English speaker get this instantly?"
If not — say it differently, or skip it.

HARD RULES:
- Each "text" field: max 2 sentences, max 20 words total.
- If revenue dropped vs last quarter, say WHY (seasonality? one-off event?) — don't just flag it.
- Only use facts from the data below. No added context from training data.
- Copy numbers with their unit, rounded at most ("$62 billion", "12%"). Every number is checked automatically; a sentence with a wrong number is thrown away.

GOOD vs BAD:
Bad: "FCF deterioration: Free cash flow negative $18B; working capital pressure evident."
Good: "Cash tight this quarter: Amazon spent more than it earned — typical after the holiday rush."

Bad: "P/E of 37× signals premium valuation relative to historical averages."
Good: "Stock is pricey: investors are betting heavily on future growth continuing."

Return ONLY valid JSON:
[
  {{"type":"catalyst","label":"CATALYST","emoji":"🟢","title":"2-4 word title","text":"What's going well, in plain terms."}},
  {{"type":"risk","label":"RISK","emoji":"🔴","title":"2-4 word title","text":"Main concern — explained simply, with context."}},
  {{"type":"outlook","label":"OUTLOOK","emoji":"🔮","title":"2-4 word title","text":"What to watch next, in plain language."}}
]

Data:
{data}"""

    # Our own single retry, so the SDK's retries are off; worst case ~40s in total
    client = anthropic.Anthropic(api_key=ANTHROPIC_API_KEY, timeout=20.0, max_retries=0)
    for attempt in (1, 2):
        try:
            msg = client.messages.create(
                model=CLAUDE_MODEL,
                max_tokens=600,
                messages=[{"role": "user", "content": prompt}],
            )
            return parse_highlights(msg.content[0].text)
        except Exception as e:
            print(f"[Claude highlights] attempt {attempt} failed: {e!r}")
    return []

def get_sec_insights(mda_text: str, company_name: str, unit: float | None = None, known: str = "") -> dict | None:
    """Extract a free-form executive brief from MD&A — no forced categories."""
    if not unit and (m := UNIT_RE.search(html.unescape(mda_text))):
        unit = SCALES[(m[1] or m[2]).lower()[:-1]]     # stated inside the excerpt itself
    unit_word = {1e3: "thousands", 1e6: "millions", 1e9: "billions"}.get(unit)
    unit_note = (
        f"Tables in this filing are in {unit_word} of dollars. A table entry of 62,056 means {fmt(62056 * unit)}, "
        f"not {fmt(62056 * unit / 1000)}. Amounts already written with a unit are final."
        if unit_word else
        "The unit of the table amounts is unknown. Only use dollar amounts that are written with their unit (million, billion)."
    )
    try:
        client = anthropic.Anthropic(api_key=ANTHROPIC_API_KEY)
        msg = client.messages.create(
            model=CLAUDE_MODEL,
            max_tokens=600,
            messages=[{
                "role": "user",
                "content": f"""Read {company_name}'s latest 10-Q filing excerpt and write 4 short insights for a business professional in sales or account management.

WHO IS READING THIS:
Someone smart who reads the news and understands business — but has never studied finance or worked at a bank.
They know: revenue = sales, profit = what's left over, growth is good, debt is risky.
They don't know: financial instruments, accounting mechanics, or investment terminology.

HOW TO WRITE:
Imagine explaining this over coffee to a sharp colleague before a client meeting.
Before writing each sentence, ask: "Would a non-native English speaker understand this instantly?"
Use only common, everyday words — the kind you'd use in a Slack message or email.
No unusual vocabulary, no metaphors, no idioms. Simple and direct.

HARD RULES — follow exactly:
1. Exactly 4 insights. Not 3, not 5. Four.
2. Each "text": ONE sentence, maximum 15 words. Count every word. If you hit 16, cut one word.
3. Every company name, number, and specific fact MUST come from the MD&A text or the known figures. If you cannot find it there, do not write it. Do not calculate new numbers.
   UNITS: {unit_note} Write large amounts as "$62.1 billion" or "$927 million", never "$62,056 million".
   Every number is checked automatically; a sentence with a wrong number or unit is thrown away.
4. No background from your own training data — not even to "add context."

Example of correct length (count: 13 words):
"Revenue nearly doubled — profits grew 3× faster because costs barely moved."

Example too long (count: 22 words — NOT acceptable):
"Revenue jumped 85% to $81.6B year-over-year, with gross profit margin holding steady at 75% as costs barely moved."

Return ONLY valid JSON (no markdown):
{{
  "headline": "One plain sentence. Max 15 words.",
  "insights": [
    {{"title": "2–4 word label", "text": "One sentence. Max 15 words."}}
  ]
}}

KNOWN FIGURES (from Yahoo Finance; the filing may cover a different quarter):
{known}

MD&A:
{write_units(mda_text, unit)}"""
            }]
        )
        raw = msg.content[0].text.strip()
        if raw.startswith("```"):
            raw = raw.split("```")[1]
            if raw.startswith("json"):
                raw = raw[4:]
        cleaned = raw.strip()
        try:
            return json.loads(cleaned)
        except json.JSONDecodeError as je:
            print(f"[Claude SEC insights] JSON parse error: {je}")
            print(f"[Claude SEC insights] Raw response (first 500): {cleaned[:500]}")
            return None
    except Exception as e:
        print(f"[Claude SEC insights] {e}")
        return None

# ── FMP profile ───────────────────────────────────────────────────────────────
async def get_fmp_profile(ticker: str) -> dict:
    """Fetch company profile from Financial Modeling Prep API."""
    if not FMP_API_KEY:
        return {}
    try:
        async with httpx.AsyncClient(timeout=10.0) as client:
            r = await client.get(
                f"https://financialmodelingprep.com/api/v3/profile/{ticker}",
                params={"apikey": FMP_API_KEY},
            )
            if r.status_code == 200:
                data = r.json()
                if data and isinstance(data, list):
                    return data[0]
    except Exception as e:
        print(f"[FMP profile] {e}")
    return {}

# ── Main route ────────────────────────────────────────────────────────────────
@app.get("/health")
async def health():
    return {"status": "ok"}

@app.post("/api/analyze")
async def analyze(req: AnalyzeRequest, request: Request):
    # Example companies: saved result, before rate limits and paid calls
    example = load_example(req.domain)
    if example:
        return example

    check_rate_limit(request.client.host)
    if not ANTHROPIC_API_KEY:
        raise HTTPException(500, "ANTHROPIC_API_KEY not configured")

    domain       = req.domain.strip().lower()
    company_name = extract_company_name(domain)

    # ── 1. Resolve domain → ticker ───────────────────────────────────────────
    ticker_symbol = None
    US_EXCHANGES  = {"NMS", "NYQ", "NGM", "NCM", "ASE", "PCX", "BTS"}

    try:
        search = yf.Search(company_name, max_results=10)
        quotes = search.quotes or []
        for q in quotes:
            if q.get("quoteType") == "EQUITY" and q.get("exchange") in US_EXCHANGES:
                ticker_symbol = q["symbol"]
                break
        if not ticker_symbol:
            for q in quotes:
                if q.get("quoteType") == "EQUITY":
                    ticker_symbol = q["symbol"]
                    break
        if not ticker_symbol and quotes:
            ticker_symbol = quotes[0].get("symbol")
    except Exception as e:
        print(f"[yfinance search] {e}")

    if not ticker_symbol:
        raise HTTPException(404, f"No US-listed company found for '{domain}'.")

    # ── 2. Fetch financial data from Yahoo Finance (with browser session) ───
    yf_session = requests.Session()
    yf_session.headers.update({
        "User-Agent": (
            "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
            "AppleWebKit/537.36 (KHTML, like Gecko) "
            "Chrome/125.0.0.0 Safari/537.36"
        ),
        "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
        "Accept-Language": "en-US,en;q=0.5",
    })

    ticker = yf.Ticker(ticker_symbol, session=yf_session)
    info = {}
    income_q = None
    cf_q = None
    for attempt in range(3):
        try:
            info     = ticker.info or {}
            income_q = ticker.quarterly_income_stmt
            cf_q     = ticker.quarterly_cashflow
            if income_q is not None and not income_q.empty:
                break
            print(f"[yfinance] attempt {attempt+1}: empty data for {ticker_symbol}, retrying…")
        except Exception as e:
            print(f"[yfinance] attempt {attempt+1} error: {e}")
            if attempt == 2:
                raise HTTPException(503, f"Could not retrieve financial data for {ticker_symbol}")

    if income_q is None or income_q.empty:
        raise HTTPException(404, f"No income statement data for {ticker_symbol}")

    # ── 2b. FMP profile (company info yfinance can't provide on cloud) ───────
    fmp = await get_fmp_profile(ticker_symbol)
    print(f"[FMP profile] got keys: {list(fmp.keys())[:8] if fmp else 'empty'}")

    # ── 3. Process numbers ───────────────────────────────────────────────────
    cols     = income_q.columns.tolist()
    latest   = income_q[cols[0]]
    year_ago = quarters_back(cols, 5)[4][1]   # same quarter last year, matched by date
    prev_q   = quarters_back(cols, 2)[1][1]   # previous quarter, None if Yahoo skipped it
    yoy_base = income_q[year_ago] if year_ago is not None else None
    qoq_base = income_q[prev_q]   if prev_q   is not None else None

    revenue      = get_revenue(latest)
    net_income   = safe_val(latest, "Net Income")
    gross_profit = safe_val(latest, "Gross Profit")

    revenue_yoy    = yoy(revenue, get_revenue(yoy_base))
    net_income_yoy = yoy(net_income, safe_val(yoy_base, "Net Income"))
    gross_margin   = pct(gross_profit, revenue)
    net_margin     = pct(net_income, revenue)

    eps      = first_num(fmp.get("eps"), info.get("trailingEps"))
    ebitda   = first_num(info.get("ebitda"))
    # A market cap, price or P/E of 0 is never real, so 0 counts as missing here
    mkt_cap  = first_num(fmp.get("mktCap") or None, info.get("marketCap") or None)
    pe_ratio = first_num(fmp.get("pe") or None, info.get("trailingPE") or None)
    pe_ratio = round(pe_ratio, 1) if pe_ratio is not None else None

    fcf = None
    if cf_q is not None and not cf_q.empty:
        fcf = safe_val(cf_q[cf_q.columns[0]], "Free Cash Flow")

    # Revenue trend — last 4Q, oldest first
    trend = []
    for when, c in quarters_back(cols, 4):
        d = income_q[c] if c is not None else None
        trend.append({
            "period":      quarter_label(when),
            "revenue":     get_revenue(d),
            "netIncome":   safe_val(d, "Net Income"),
            "grossProfit": safe_val(d, "Gross Profit"),
        })
    trend = trim_empty(trend[::-1])

    # Margin trend — last 6Q, oldest first
    margin_trend = []
    for when, c in quarters_back(cols, 6):
        d   = income_q[c] if c is not None else None
        rev = get_revenue(d)
        oi  = safe_val(d, "Operating Income")
        if oi is None:
            oi = safe_val(d, "EBIT")
        margin_trend.append({
            "period":           quarter_label(when),
            "grossMargin":      pct(safe_val(d, "Gross Profit"), rev),
            "operatingMargin":  pct(oi, rev),
            "netMargin":        pct(safe_val(d, "Net Income"), rev),
        })
    margin_trend = trim_empty(margin_trend[::-1])

    # Stock price history — weekly samples over 1 year
    stock_history = []
    current_price = first_num(fmp.get("price") or None, info.get("currentPrice") or None, info.get("regularMarketPrice") or None)
    try:
        hist = yf.Ticker(ticker_symbol, session=yf_session).history(period="1y")
        print(f"[stock history] rows={len(hist)}, cols={list(hist.columns) if not hist.empty else []}")
        if not hist.empty:
            sampled = hist["Close"].iloc[::5]   # every ~5 trading days ≈ weekly
            prices  = [float(p) for p in sampled if float(p) > 0]
            if prices:
                sorted_p = sorted(prices)
                median_p = sorted_p[len(sorted_p) // 2]
                for date, price in sampled.items():
                    p = float(price)
                    if p > 0 and p > median_p / 3 and p < median_p * 3:
                        stock_history.append({
                            "date":  pd.Timestamp(date).strftime("%b '%y"),
                            "price": round(p, 2),
                        })
            print(f"[stock history] {len(stock_history)} points, first={stock_history[0] if stock_history else None}")
        else:
            print(f"[stock history] empty dataframe for {ticker_symbol}")
    except Exception as e:
        print(f"[stock history] ERROR: {e}")

    period_str = quarter_label(cols[0]) if cols else ""

    # CEO — FMP returns it directly; fall back to yfinance officers list
    ceo = fmp.get("ceo") or None
    if not ceo:
        for officer in info.get("companyOfficers", []):
            title = officer.get("title", "").upper()
            if "CEO" in title or "CHIEF EXECUTIVE" in title:
                ceo = officer.get("name")
                break

    # ── 4. Claude: financial highlights ─────────────────────────────────────
    trend_lines = "\n".join(
        f"  {q['period']}: Revenue {fmt(q['revenue'])}, Net Income {fmt(q['netIncome'])}"
        for q in trend
    )

    # QoQ change (latest vs previous quarter)
    qoq_rev = yoy(revenue, get_revenue(qoq_base))
    qoq_ni  = yoy(net_income, safe_val(qoq_base, "Net Income"))
    fmt_pct = lambda v: f"{v:.1f}%" if v is not None else "N/A"

    company_name_full = fmp.get("companyName") or info.get("longName") or info.get("shortName") or ticker_symbol
    company_sector    = fmp.get("sector")   or info.get("sector",   "N/A")
    company_industry  = fmp.get("industry") or info.get("industry", "N/A")

    claude_data = f"""Company: {company_name_full} ({ticker_symbol})
Sector: {company_sector} | Industry: {company_industry}
Latest Quarter: {period_str}

YEAR-OVER-YEAR (same quarter last year):
  Revenue:      {fmt(revenue)}    | YoY: {f'{revenue_yoy:+.1f}%' if revenue_yoy is not None else 'N/A'}
  Net Income:   {fmt(net_income)} | YoY: {f'{net_income_yoy:+.1f}%' if net_income_yoy is not None else 'N/A'}
  Gross Margin: {fmt_pct(gross_margin)}
  Net Margin:   {fmt_pct(net_margin)}
  Market Cap:   {fmt(mkt_cap)}
  P/E Ratio:    {f'{pe_ratio:.1f}×' if pe_ratio else 'N/A'}

VS. PREVIOUS QUARTER (explain seasonality if relevant — e.g. Q1 is always lower after holiday Q4):
  Revenue vs. last quarter:    {f'{qoq_rev:+.1f}%' if qoq_rev is not None else 'N/A'}
  Net Income vs. last quarter: {f'{qoq_ni:+.1f}%'  if qoq_ni  is not None else 'N/A'}

QUARTERLY TREND (oldest → newest):
{trend_lines}

N/A means our data source lacks the figure, not that the company failed to report it.
Do not mention N/A figures or write a highlight about missing data."""

    metrics = {
        "revenue":        revenue,
        "revenue_yoy":    revenue_yoy,
        "net_income":     net_income,
        "net_income_yoy": net_income_yoy,
        "gross_margin":   gross_margin,
        "net_margin":     net_margin,
        "eps":            eps,
        "eps_yoy":        None,
        "free_cash_flow": fcf,
        "fcf_yoy":        None,
        "market_cap":     mkt_cap,
        "current_price":  current_price,
        "pe_ratio":       pe_ratio,
        "ebitda":         ebitda,
        "period":         period_str,
    }
    employees = fmp.get("fullTimeEmployees") or info.get("fullTimeEmployees")
    figures = known_figures(metrics, trend, margin_trend, qoq_rev, qoq_ni, employees)
    periods = " ".join(q["period"] for q in trend + margin_trend)
    skip    = topic_words(company_name_full)   # the company's own name proves nothing

    highlights = keep_verified(get_highlights(claude_data), figures, None, skip, periods)

    # ── 5. SEC EDGAR: fetch 10-Q MD&A + deep insights ───────────────────────
    sec_insights = None
    try:
        fetched = await fetch_10q_mda(ticker_symbol)
        if fetched:
            mda_text, unit = fetched
            quarter = f"{period_str} (quarter ending {pd.Timestamp(cols[0]).date()})"
            known = "\n".join(
                f"  {f['name']}, {f.get('old') or quarter}: "
                + (fmt(f["value"]) if f["kind"] == "money" else f"{f['value']:+.1f}%" if f["kind"] == "change" else f"{f['value']:.1f}%")
                for f in figures if f["name"] in (
                    "Revenue", "Net income", "Gross margin", "Net margin", "Free cash flow",
                    "Revenue change vs same quarter last year", "Net income change vs same quarter last year")
            )
            draft = get_sec_insights(mda_text, company_name_full, unit, known)
            sec_insights = check_sec_insights(draft, figures, Filing(mda_text, unit), skip, periods)
    except Exception as e:
        print(f"[SEC insights] Skipping due to error: {e}")

    # ── 6. Return ────────────────────────────────────────────────────────────
    return {
        "company": {
            "name":        company_name_full,
            "ticker":      ticker_symbol,
            "sector":      company_sector,
            "industry":    company_industry,
            "logo":        fmp.get("image") or f"https://logo.clearbit.com/{domain}",
            "website":     fmp.get("website")  or info.get("website"),
            "ceo":         ceo,
            "employees":   employees,
            "exchange":    fmp.get("exchangeShortName") or info.get("exchange"),
            "description": (fmp.get("description") or info.get("longBusinessSummary") or "")[:300],
        },
        "metrics":        metrics,
        "revenue_trend":  trend,
        "margin_trend":   margin_trend,
        "stock_history":  stock_history,
        "highlights":     highlights,
        "sec_insights":   sec_insights,
    }
