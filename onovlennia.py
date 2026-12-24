#!/usr/bin/env python3
"""Щоденне оновлення відкритих судових даних для застосунку «Мої справи».

Джерело: Державна судова адміністрація України, https://dsa.court.gov.ua/dsa/inshe/oddata/
Дані діляться на частини за номером справи, стискаються й шифруються AES-256-GCM.
Номери справ користувача сюди не потрапляють. Журнал GitHub бачать інші люди,
тому тут друкуються лише підсумки: без записів, фраз і ключа.

Файл частин: b"MSP1", кількість частин N, N+2 довжин (uint32 BE), далі самі частини.
Частина N — збіги Детекту, частина N+1 — запасна. Частина = nonce(12) + шифротекст.
"""
import base64, csv, gzip, hashlib, heapq, hmac, io, json, os, re, struct, subprocess, sys, time, zipfile
from datetime import datetime, timezone

SITE = "https://dsa.court.gov.ua"
TMP = os.environ.get("RUNNER_TEMP", "/tmp")
REPO = os.environ.get("GITHUB_REPOSITORY", "")
TAG = os.environ.get("TAG", "dani")
BRANCH = os.environ.get("BRANCH", "main")
FIRST_YEAR = int(os.environ.get("FIRST_YEAR", "2015"))
ONLY = [x for x in os.environ.get("ONLY", "").split(",") if x]
MANIFEST = "manifest.json"
DAY = 86400
csv.field_size_limit(1 << 24)


class Stop(Exception):
    """Зрозуміла причина, яку можна показати в журналі."""


def say(text):
    print(text, flush=True)
    if os.environ.get("GITHUB_STEP_SUMMARY"):
        with open(os.environ["GITHUB_STEP_SUMMARY"], "a", encoding="utf-8") as f:
            f.write(text + "\n\n")


def curl(url, out, *extra, limit=2400):
    r = subprocess.run(["curl", "-sS", "--fail", "--retry", "4", "--retry-delay", "20", "--connect-timeout", "30",
                        "--max-time", str(limit), "-o", out, *extra, url], capture_output=True, text=True)
    if r.returncode:
        raise Stop("сайт ДСА не віддав дані: " + (r.stderr.strip().splitlines() or ["невідомо"])[-1][:160])


# ---------- налаштування ----------

def settings():
    lines = [x.strip() for x in os.environ.get("MOI_SPRAVY", "").splitlines() if x.strip()]
    if not lines:
        return None, []
    m = re.fullmatch(r"MS1\.([A-Za-z0-9_-]{43})", lines[0])
    if not m:
        raise Stop("секрет MOI_SPRAVY скопійовано не повністю. Скопіюйте його із застосунку ще раз.")
    terms = []
    for t in lines[1:]:
        if 3 <= len(t) <= 80 and t not in terms:
            terms.append(t)
    return base64.urlsafe_b64decode(m.group(1) + "="), terms[:12]


# ---------- пошук файлів ----------

def links(number, ext):
    path = TMP + "/page.html"
    curl(f"{SITE}/dsa/inshe/oddata/{number}/", path, limit=120)
    page = open(path, encoding="utf-8", errors="replace").read()
    found = []
    marks = list(re.finditer(r'(?:https://dsa\.court\.gov\.ua/+storage/portal)?/open_data_files/\d+/%d/[a-z0-9_-]+\.%s' % (number, ext), page, re.I))
    for i, m in enumerate(marks):
        part = page[m.end():marks[i + 1].start() if i + 1 < len(marks) else m.end() + 3000]
        size = re.search(r"([\d.]+)\s*MB", part)
        url = m.group(0) if m.group(0).startswith("https") else SITE + m.group(0)
        if url not in [x[0] for x in found]:
            found.append((url, float(size.group(1)) if size else 0.0))
    if not found:
        raise Stop("на сторінці ДСА немає посилання на файл")
    return found


def decision_years():
    path = TMP + "/list.json"
    form = {"sEcho": "1", "iColumns": "5", "iDisplayStart": "0", "iDisplayLength": "100", "iSortCol_0": "3", "sSortDir_0": "desc",
            "iSortingCols": "1", "q_ver": "arbitr", "date": "~", "sSearch": "судових рішень",
            "court": "Державна судова адміністрація України"}
    extra = ["-H", "X-Requested-With: XMLHttpRequest", "-e", SITE + "/dsa/inshe/oddata/"]
    for k, v in form.items():
        extra += ["--data-urlencode", f"{k}={v}"]
    curl(SITE + "/opendata_data.php", path, *extra, limit=120)
    text = json.dumps(json.loads(open(path, "rb").read().decode("utf-8", "replace")).get("aaData", []), ensure_ascii=False)
    rows = json.loads(text)
    years = {}
    for row in rows:
        line = json.dumps(row, ensure_ascii=False)
        y = re.search(r"судових рішень за (20\d\d)", line)
        n = re.search(r"oddata/(\d+)", line) or re.search(r"json=(\d+)", line)
        if y and n:
            years[int(y.group(1))] = int(n.group(1))
    return years, (rows[0] if rows else None)


# ---------- читання ----------

def flat(x):
    return " ".join(x.split()) if "\n" in x or "\t" in x or "\r" in x or "  " in x else x.strip()


def iso(x):
    if x[4:5] == "-" and x[7:8] == "-":
        return x[:10]
    m = re.match(r"(\d{4})-(\d\d)-(\d\d)", x) or None
    if m:
        return m.group(0)
    m = re.match(r"(\d\d)\.(\d\d)\.(\d{4})", x)
    return f"{m.group(3)}-{m.group(2)}-{m.group(1)}" if m else ""


def table(stream, need):
    f = io.TextIOWrapper(stream, encoding="utf-8-sig", errors="replace", newline="")
    rows = csv.reader(f, delimiter="\t")
    head = [h.strip().lower() for h in next(rows, [])]
    if head != need:
        raise Stop("ДСА змінила формат файла. Стовпці: " + ", ".join(head)[:300])
    for row in rows:
        if len(row) == len(need):
            yield row


ZAS = ["date", "judges", "case", "court_name", "court_room", "case_involved", "case_description"]
STAN = ["court_name", "case_number", "case_proc", "registration_date", "judge", "judges", "participants", "stage_date",
        "stage_name", "cause_result", "cause_dep", "type", "description"]
RISH = ["doc_id", "court_code", "judgment_code", "justice_kind", "category_code", "cause_num", "adjudication_date",
        "receipt_date", "judge", "doc_url", "status", "date_publ"]


def read_zas(path):
    """(справа, поля, дата для сортування, збіг: [дата, № рішення, текст])"""
    with open(path, "rb") as f:
        head = f.readline().decode("utf-8-sig").replace('"', "").strip().lower().split("\t")
        if len(head) != 7 or head[0] != "date" or head[2] != "case":
            raise Stop("ДСА змінила формат розкладу. Стовпці: " + ", ".join(head)[:300])
        f.seek(0)
        for r in table(f, head):
            r = [flat(x) for x in r]
            m = re.fullmatch(r"(\d\d)\.(\d\d)\.(\d{4}) (\d\d:\d\d)", r[0])
            if not m:
                continue
            shown = r[0]
            r[0] = f"{m.group(3)}-{m.group(2)}-{m.group(1)}T{m.group(4)}"
            yield r[2], r, r[0], (shown, "", [r[5], r[6], r[3], r[1]])


def read_stan(path):
    with zipfile.ZipFile(path) as z:
        for e in z.infolist():
            if e.filename.lower().endswith(".csv") and e.file_size:
                with z.open(e) as f:
                    for r in table(f, STAN):
                        r = [flat(x) for x in r]
                        yield r[1], r, iso(r[7]) or iso(r[3]), (r[7] or r[3], "", [r[8], r[6], r[12], r[0], r[4]])


def read_rish(path):
    with zipfile.ZipFile(path) as z:
        names = {e.filename.lower().rsplit("/", 1)[-1]: e for e in z.infolist()}

        def book(name, need):
            with z.open(names[name]) as f:
                return {r[0]: [flat(x) for x in r[1:]] for r in table(f, need)}

        inst = book("instances.csv", ["instance_code", "name"])
        regions = book("regions.csv", ["region_code", "name"])
        kinds = book("justice_kinds.csv", ["justice_kind", "name"])
        forms = book("judgment_forms.csv", ["judgment_code", "name"])
        cats = book("cause_categories.csv", ["category_code", "name"])
        courts = {}
        for code, (name, i, g) in book("courts.csv", ["court_code", "name", "instance_code", "region_code"]).items():
            courts[code] = (name, inst.get(i, [""])[0], regions.get(g, [""])[0])
        with z.open(names["documents.csv"]) as f:
            for r in table(f, RISH):
                if not r[0].isdigit():
                    continue
                case = flat(r[5])
                court = courts.get(r[1], ("", "", ""))
                form, kind, cat = forms.get(r[2], [""])[0], kinds.get(r[3], [""])[0], cats.get(r[4], [""])[0]
                day = iso(r[6])
                yield case, [case, r[0], day, form, court[0], flat(r[8]), kind, court[1], court[2], cat,
                             iso(r[7]), iso(r[11]), r[10].strip()], day, (day, r[0], [form, court[0], flat(r[8]), cat])


# ---------- пакування ----------

def pack(name, ver, rows, n, key, terms, kind, out):
    from cryptography.hazmat.primitives.ciphers.aead import AESGCM
    box = AESGCM(key)
    parts = [bytearray() for _ in range(n)]
    low = [(t, t.lower()) for t in terms]
    top = {t: [] for t in terms}
    counts = {t: 0 for t in terms}
    total = 0
    for case, fields, day, hit in rows:
        if not case:
            continue
        line = "\t".join(fields)
        parts[int.from_bytes(hashlib.sha256(case.encode()).digest()[:4], "big") % n] += line.encode() + b"\n"
        total += 1
        if low:
            small = line.lower()
            for t, s in low:
                if s in small:
                    counts[t] += 1
                    text = " · ".join(x for x in hit[2] if x)[:600]
                    item = (day, total, [t, kind, case, hit[0], hit[1], text])
                    heapq.heappush(top[t], item) if len(top[t]) < 50 else heapq.heappushpop(top[t], item)

    hits = [x[2] for t in terms for x in sorted(top[t], reverse=True)]
    extra = {"queries": terms, "hits": hits, "counts": {f"{t}|{kind}": counts[t] for t in terms}}
    lengths, body = [], out + ".body"
    with open(body, "wb") as f:
        for i in range(n + 2):
            raw = bytes(parts[i]) if i < n else json.dumps(extra, ensure_ascii=False).encode() if i == n else b""
            if i < n:
                parts[i] = None
            if not raw:
                lengths.append(0)
                continue
            nonce = os.urandom(12)
            data = nonce + box.encrypt(nonce, gzip.compress(raw, 6, mtime=0), f"{name}|{ver}|{i}".encode())
            f.write(data)
            lengths.append(len(data))
    with open(out, "wb") as f, open(body, "rb") as b:
        f.write(b"MSP1" + struct.pack(">I", n) + struct.pack(f">{n + 2}I", *lengths))
        while chunk := b.read(1 << 20):
            f.write(chunk)
    os.remove(body)
    return total, max(lengths[:n])


# ---------- GitHub ----------

def run(*args, check=True):
    r = subprocess.run(args, capture_output=True, text=True)
    if check and r.returncode:
        raise Stop(f"GitHub: {args[0]} {args[1]} не виконано: " + (r.stderr.strip().splitlines() or [""])[-1][:200])
    return r


def save_manifest(man, message):
    with open(MANIFEST, "w", encoding="utf-8") as f:
        json.dump(man, f, ensure_ascii=False, indent=1, sort_keys=True)
    run("git", "add", MANIFEST)
    if run("git", "diff", "--cached", "--quiet", check=False).returncode == 0:
        return
    run("git", "-c", "user.name=github-actions[bot]", "-c",
        "user.email=41898282+github-actions[bot]@users.noreply.github.com", "commit", "-qm", message)
    for attempt in range(4):
        if run("git", "push", "-q", "origin", "HEAD:" + BRANCH, check=False).returncode == 0:
            return
        time.sleep(5)
        run("git", "pull", "-q", "--rebase", "origin", BRANCH)
    raise Stop("не вдалося зберегти перелік даних")


def assets():
    r = run("gh", "api", "--paginate", f"repos/{REPO}/releases/tags/{TAG}", "--jq", ".id")
    rid = r.stdout.split()[0]
    r = run("gh", "api", "--paginate", f"repos/{REPO}/releases/{rid}/assets?per_page=100", "--jq", '.[]|"\\(.id) \\(.name)"')
    return [x.split(" ", 1) for x in r.stdout.splitlines()]


def main():
    key, terms = settings()
    if key is None:
        say("⏸ Ще немає секрету MOI_SPRAVY. Скопіюйте його в застосунку: «Опції» → «Підключення GitHub».")
        return 0
    now = int(time.time())
    key_id = hashlib.sha256(b"moi-spravy key id" + key).hexdigest()[:12]
    terms_id = hmac.new(key, "\n".join(terms).encode(), "sha256").hexdigest()[:12]
    try:
        man = json.load(open(MANIFEST, encoding="utf-8"))
    except (OSError, ValueError):
        man = {}
    if man.get("key") != key_id:
        man = {"sets": {}}
    man.update(v=1, key=key_id, repo=REPO, tag=TAG)
    sets = man["sets"]
    before = {f"{k}-{s['ver']}.pack" for k, s in sets.items()}
    if run("gh", "release", "view", TAG, "-R", REPO, check=False).returncode:
        run("gh", "release", "create", TAG, "-R", REPO, "--target", BRANCH, "--title", "Дані для застосунку",
            "--notes", "Зашифровані відкриті дані. Джерело: Державна судова адміністрація України, https://dsa.court.gov.ua/dsa/inshe/oddata/")

    failed = []
    year = datetime.now(timezone.utc).year
    jobs = [("zas", 513, "csv", 2048, "Засідання", read_zas), ("stan", 532, "zip", 2048, "Стан", read_stan)]
    try:
        years, _ = decision_years()
        if not years:
            raise Stop("перелік років порожній")
        man["years"] = {str(k): v for k, v in years.items()}
    except Exception as e:
        failed.append("перелік років")
        say(f"⚠️ Перелік років рішень: {e if isinstance(e, Stop) else type(e).__name__}. Беру попередній.")
        years = {int(k): v for k, v in man.get("years", {}).items()}
    for y in sorted(years, reverse=True):
        if y >= FIRST_YEAR:
            jobs.append((f"r{y}", years[y], "zip", 8192, "Рішення", read_rish))

    renewed = 0
    for name, number, ext, n, kind, reader in jobs:
        if ONLY and name not in ONLY:
            continue
        old = sets.get(name)
        y = int(name[1:]) if name[0] == "r" else year
        detect = y >= year - 1
        want = terms_id if detect else ""
        same_terms = old and old.get("terms") == want
        if old and y < year and same_terms and (now - old["at"] < 7 * DAY or renewed >= 2):
            continue
        began = time.time()
        src, out = f"{TMP}/{name}.{ext}", f"{TMP}/{name}.pack"
        try:
            found = links(number, ext)
            biggest = max(s for _, s in found)
            url, size = next(x for x in found if x[1] >= biggest * 0.6)
            if old and old["src"] == url and same_terms:
                old["at"] = now if y < year else old["at"]
                say(f"= {name}: у ДСА ще немає новішого файла")
                continue
            curl(url, src)
            ver = datetime.now(timezone.utc).strftime("%Y%m%d%H%M%S")
            total, biggest_part = pack(name, ver, reader(src), n, key, terms if detect else [], kind, out)
            if total < 1000 or old and total < old["rows"] * 0.5 and now - old["at"] < 14 * DAY:
                raise Stop(f"файл схожий на неповний ({total} записів). Залишаю попередні дані")
            asset = f"{TMP}/{name}-{ver}.pack"
            os.replace(out, asset)
            for attempt in range(3):
                r = run("gh", "release", "upload", TAG, asset, "-R", REPO, "--clobber", check=False)
                if r.returncode == 0:
                    break
                time.sleep(20)
            else:
                raise Stop("GitHub не прийняв файл: " + (r.stderr.strip().splitlines() or [""])[-1][:200])
            sets[name] = {"ver": ver, "n": n, "src": url, "rows": total, "size": os.path.getsize(asset), "terms": want, "at": now}
            if y < year and old:
                renewed += 1
            save_manifest(man, f"Дані {name} оновлено")
            say(f"✅ {name}: {total} записів, {os.path.getsize(asset) / 1048576:.0f} МБ, "
                f"найбільша частина {biggest_part / 1024:.0f} КБ, {time.time() - began:.0f} с")
        except Exception as e:
            failed.append(name)
            say(f"❌ {name}: {e if isinstance(e, Stop) else type(e).__name__}")
        finally:
            for p in (src, out, out + ".body"):
                if os.path.exists(p):
                    os.remove(p)
            if name in sets and os.path.exists(f"{TMP}/{name}-{sets[name]['ver']}.pack") and not os.environ.get("KEEP"):
                os.remove(f"{TMP}/{name}-{sets[name]['ver']}.pack")

    man["checked"] = now
    save_manifest(man, "Перевірено дані ДСА")
    keep = before | {f"{k}-{s['ver']}.pack" for k, s in sets.items()}
    for number, asset in assets():
        if asset not in keep:
            run("gh", "api", "-X", "DELETE", f"repos/{REPO}/releases/assets/{number}", check=False)
    say("Готово." if not failed else "Не оновлено: " + ", ".join(failed) + ". Попередні дані збережено.")
    return 1 if failed else 0


if __name__ == "__main__":
    try:
        sys.exit(main())
    except Stop as e:
        say(f"❌ {e}")
        sys.exit(1)
