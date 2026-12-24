import csv, gzip, hashlib, io, os, re, subprocess, sys, time, zipfile
nabir = sys.argv[1]
tmp = os.environ.get("RUNNER_TEMP", "/tmp")
test = os.environ.get("TEST_ZIP")
csv.field_size_limit(1 << 24)
t0 = time.time()

def curl(url, out):
    subprocess.run(["curl", "-sS", "--fail", "--retry", "3", "--retry-delay", "15", "--connect-timeout", "30",
                    "--max-time", "2400", "-o", out, url], check=True)

if test:
    z = test
else:
    curl(f"https://dsa.court.gov.ua/dsa/inshe/oddata/{nabir}/", tmp + "/p.html")
    page = open(tmp + "/p.html", encoding="utf-8", errors="replace").read()
    links = re.findall(r'https://dsa\.court\.gov\.ua/+storage/portal/open_data_files/\d+/%s/[a-z0-9_-]+\.zip' % nabir, page)
    print("посилань на zip:", len(links), flush=True)
    z = tmp + "/d.zip"
    curl(links[0], z)
print(f"zip: {os.path.getsize(z)/1048576:.1f} МБ, {time.time()-t0:.0f} с", flush=True)

names = ("case", "case_number", "cause_num")
with zipfile.ZipFile(z) as a:
    for e in a.infolist()[:40]:
        print("файл", e.filename, f"{e.file_size/1048576:.1f} МБ, стиснуто {e.compress_size/1048576:.1f} МБ")
    print("усього файлів:", len(a.infolist()), flush=True)
    seen = {}
    total = size = 0
    sample = []
    cases = set()
    years = {}
    for e in a.infolist():
        if not e.filename.lower().endswith(".csv"):
            continue
        with a.open(e) as raw:
            f = io.TextIOWrapper(raw, encoding="utf-8-sig", errors="replace", newline="")
            first = f.readline()
            sep = "\t" if first.count("\t") >= max(first.count(","), first.count(";")) and "\t" in first else (";" if ";" in first else ",")
            head = next(csv.reader([first], delimiter=sep))
            key = tuple(head)
            if key not in seen:
                seen[key] = e.filename
                print("стовпці", e.filename, repr(sep), head, flush=True)
            i = next((k for k, h in enumerate(head) if h.strip().lower() in names), None)
            if i is None:
                i = next((k for k, h in enumerate(head) if "case" in h.lower() or "cause" in h.lower()), None)
            if i is None or e.file_size < 1 << 20 and len(head) < 5:
                continue
            bad = 0
            for row in csv.reader(f, delimiter=sep):
                if len(row) != len(head):
                    bad += 1
                    continue
                total += 1
                n = row[i].strip()
                h = int(hashlib.sha256(n.encode()).hexdigest()[:8], 16)
                if h % 256 == 0:
                    cases.add(n)
                    sample.append("\t".join(row))
                    m = re.search(r"/(\d\d)(?:-|$)", n)
                    y = m.group(1) if m else "?"
                    years[y] = years.get(y, 0) + 1
            if bad:
                print("нестандартних рядків", e.filename, bad)
packed = len(gzip.compress("\n".join(sample).encode()))
print(f"рядків {total}; справ приблизно {len(cases)*256}; 1/256 усіх даних у gzip {packed/1048576:.2f} МБ; разом приблизно {packed/4096:.0f} МБ")
print("рядки за роком справи (вибірка 1/256):", dict(sorted(years.items(), key=lambda x: -x[1])[:14]))
print(f"час {time.time()-t0:.0f} с")
