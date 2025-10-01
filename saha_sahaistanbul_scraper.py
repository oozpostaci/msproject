import re
import time
import sys
import unicodedata
from urllib.parse import urljoin
import requests
from bs4 import BeautifulSoup
import pandas as pd
from requests.adapters import HTTPAdapter, Retry

BASE = "https://www.sahaistanbul.org.tr"
LIST_URL_PATTERN = BASE + "/kume-firmalari/{page}"
START_PAGE = 1
MAX_EMPTY_PAGES = 3
SLEEP_BETWEEN_REQUESTS = 1

# ---------------- Helpers ----------------

def norm_text(s: str) -> str:
    if not s:
        return ""
    s = unicodedata.normalize("NFKC", s)
    s = s.replace("İ", "i").replace("I", "ı")
    return s.lower()

def has_ankara(text: str) -> bool:
    return "ankara" in norm_text(text or "")

def digits_only(s: str) -> str:
    return re.sub(r"\D+", "", s or "")

def phone_has_312(phone_text: str) -> bool:
    return "312" in digits_only(phone_text)

def get_retrying_session():
    session = requests.Session()
    retries = Retry(
        total=3, backoff_factor=0.7,
        status_forcelist=[429, 500, 502, 503, 504],
        allowed_methods=["HEAD","GET","OPTIONS"]
    )
    adapter = HTTPAdapter(max_retries=retries)
    session.mount("http://", adapter)
    session.mount("https://", adapter)
    session.headers.update({
        "User-Agent":
        "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
        "AppleWebKit/537.36 (KHTML, like Gecko) "
        "Chrome/119.0.0.0 Safari/537.36"
    })
    return session

def safe_get(session, url):
    try:
        r = session.get(url, timeout=20)
        r.raise_for_status()
        return r
    except requests.RequestException as e:
        print(f"[WARN] GET failed: {url} -> {e}", file=sys.stderr)
        return None

def extract_company_links(html: str):
    soup = BeautifulSoup(html, "html.parser")
    links = set()
    for a in soup.find_all("a", href=True):
        href = a["href"]
        if "/firma/" in href:
            links.add(urljoin(BASE, href))
    return sorted(links)

# ------------- Cloudflare email decode -------------
def decode_cfemail(cf_hex: str) -> str:
    try:
        r = bytes.fromhex(cf_hex)
        key = r[0]
        decoded = bytes(b ^ key for b in r[1:]).decode("utf-8", "ignore")
        return decoded
    except Exception:
        return ""

# ------------- Contact block parser -------------
def parse_contact_block(soup):
    res = {"phone": "", "email": "", "website": "", "address": ""}
    ul = soup.find("ul", class_=lambda x: x and "iletisim" in x)
    if not ul:
        for u in soup.find_all("ul"):
            cls = " ".join(u.get("class", []))
            if "iletisim" in cls:
                ul = u
                break
    if not ul:
        return res

    for li in ul.find_all("li"):
        icon = li.find("i")
        icon_classes = " ".join(icon.get("class", [])) if icon else ""

        if "phone" in icon_classes or "fa-phone" in icon_classes:
            res["phone"] = li.get_text(" ", strip=True)

        if "envelope" in icon_classes or "fa-envelope" in icon_classes:
            cf = li.find("a", class_="__cf_email__")
            if cf and cf.has_attr("data-cfemail"):
                res["email"] = decode_cfemail(cf["data-cfemail"])
            else:
                a = li.find("a", href=True)
                if a and a["href"].startswith("mailto:"):
                    res["email"] = a["href"].replace("mailto:", "").strip()
                else:
                    txt = li.get_text(" ", strip=True)
                    m = re.search(r"[\w\.-]+@[\w\.-]+\.\w+", txt)
                    if m:
                        res["email"] = m.group(0)

        if "globe" in icon_classes or "fa-globe" in icon_classes:
            a = li.find("a", href=True)
            if a:
                res["website"] = a.get("href") or a.get_text(" ", strip=True)

        if "map-marker" in icon_classes or "fa-map-marker" in icon_classes or "location" in icon_classes:
            res["address"] = li.get_text(" ", strip=True)

    return res

# --------- Extractors ---------
def extract_company_name(soup):
    # Sadece <title> kullan
    if soup.title and soup.title.get_text(strip=True):
        title_text = soup.title.get_text(strip=True)
        # sondaki site ekini temizle ( - / – / — / | varyasyonları)
        title_text = re.sub(r'[\s\u00A0]*[-|–—]\s*SAHA\s*İ?stanbul\s*$', '', title_text, flags=re.IGNORECASE)
        # bazen title'da | ile başka parçalar olabilir, ilk parçayı al
        return title_text.split("|")[0].strip()
    return ""

def extract_text_near_label(soup, label_keywords):
    text_candidates = []
    for kw in label_keywords:
        for el in soup.find_all(string=re.compile(kw, re.IGNORECASE)):
            try:
                block = el.parent.get_text(" ", strip=True)
            except Exception:
                block = str(el)
            if block:
                text_candidates.append(block)
            if el.parent and el.parent.find_next_sibling():
                sib = el.parent.find_next_sibling().get_text(" ", strip=True)
                if sib:
                    text_candidates.append(sib)
    for css in ["address","adres","contact","iletisim","iletisim-bilgileri"]:
        for el in soup.select(f".{css}"):
            text_candidates.append(el.get_text(" ", strip=True))
    for tag in ["p","li","div"]:
        for el in soup.find_all(tag):
            txt = el.get_text(" ", strip=True)
            if txt and any(kw.lower() in txt.lower() for kw in label_keywords):
                text_candidates.append(txt)
    seen, result = set(), []
    for t in text_candidates:
        tnorm = " ".join(t.split())
        if tnorm and tnorm not in seen:
            seen.add(tnorm)
            result.append(tnorm)
    return result[0] if result else ""

def extract_phone(soup):
    contact = parse_contact_block(soup)
    if contact["phone"]:
        return contact["phone"]
    txt = extract_text_near_label(soup, ["Telefon","Phone","Tel","İletişim","Contact"])
    if not txt:
        for a in soup.find_all("a", href=True):
            if a["href"].startswith("tel:"):
                return a.get_text(" ", strip=True) or a["href"].replace("tel:", "")
    m = re.search(r"(\+?\d[\d\s\-\(\)]{6,})", txt)
    return m.group(1).strip() if m else txt

def extract_email(soup):
    contact = parse_contact_block(soup)
    if contact["email"]:
        return contact["email"]
    a = soup.find("a", class_="__cf_email__")
    if a and a.has_attr("data-cfemail"):
        return decode_cfemail(a["data-cfemail"])
    a = soup.find("a", href=re.compile(r"^mailto:", re.I))
    if a:
        return a["href"].split(":",1)[-1]
    txt = soup.get_text(" ", strip=True)
    m = re.search(r"[\w\.-]+@[\w\.-]+\.\w+", txt)
    return m.group(0) if m else ""

def extract_website(soup):
    contact = parse_contact_block(soup)
    if contact["website"]:
        return contact["website"]
    a = soup.find("a", href=True)
    if a and re.match(r"^https?://", a["href"]):
        return a["href"]
    return ""

def extract_address(soup):
    contact = parse_contact_block(soup)
    if contact["address"]:
        return contact["address"]
    return extract_text_near_label(soup, ["Adres","Address","Location","Konum"])

# ---------------- Main crawl ----------------

def crawl_all():
    session = get_retrying_session()
    all_rows = []
    empty_pages = 0
    page = START_PAGE
    seen_firm_urls = set()

    while page<=24:
        list_url = LIST_URL_PATTERN.format(page=page)
        print(f"[INFO] Fetch list page {page}: {list_url}")
        r = safe_get(session, list_url)
        if r is None:
            empty_pages += 1
            if empty_pages >= MAX_EMPTY_PAGES:
                break
            page += 1
            time.sleep(SLEEP_BETWEEN_REQUESTS)
            continue

        firm_links = extract_company_links(r.text)
        print(f"  Found {len(firm_links)} firm links on page {page}")
        if not firm_links:
            empty_pages += 1
            if empty_pages >= MAX_EMPTY_PAGES:
                print("[INFO] No firm links for several pages, stopping.")
                break
            page += 1
            time.sleep(SLEEP_BETWEEN_REQUESTS)
            continue

        empty_pages = 0
        for firm_url in firm_links:
            if firm_url in seen_firm_urls:
                continue
            seen_firm_urls.add(firm_url)

            fr = safe_get(session, firm_url)
            if fr is None:
                continue

            fsoup = BeautifulSoup(fr.text, "html.parser")
            name = extract_company_name(fsoup)
            phone = extract_phone(fsoup)
            email = extract_email(fsoup)
            website = extract_website(fsoup)
            addr = extract_address(fsoup)

            all_rows.append({
                "Firma Adı": name,
                "Telefon": phone,
                "E-mail": email,
                "Website": website,
                "Adres/Notlar": addr,
                "Kaynak Link": firm_url,
                "Sayfa No": page
            })

            time.sleep(SLEEP_BETWEEN_REQUESTS)

        page += 1
        time.sleep(SLEEP_BETWEEN_REQUESTS)

    df = pd.DataFrame(all_rows).drop_duplicates(subset=["Kaynak Link"]).reset_index(drop=True)
    for col in ["Firma Adı","Telefon","E-mail","Website","Adres/Notlar"]:
        if col in df.columns:
            df[col] = df[col].fillna("").apply(lambda s: " ".join(str(s).split()))

    def is_ankara_row(row):
        #return has_ankara(row.get("Adres/Notlar","")) or phone_has_312(row.get("Telefon",""))
        return True
    df_ankara = df[df.apply(is_ankara_row, axis=1)].copy()

    #df.to_csv("saha_firmalar_full.csv", index=False, encoding="utf-8-sig")
    #df.to_excel("saha_firmalar_full.xlsx", index=False)
    #df_ankara.to_csv("saha_firmalar_ankara.csv", index=False, encoding="utf-8-sig")
    df_ankara.to_excel("saha_firmalar_ankara1.xlsx", index=False)

    print(f"[DONE] Full rows: {len(df)}")
    print(f"[DONE] Ankara-filtered rows: {len(df_ankara)}")
    return df, df_ankara

if __name__ == "__main__":
    crawl_all()
