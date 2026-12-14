#!/usr/bin/env python3
"""Turns TfL's published iBus schedules into one small file per bus route.

Source: https://ibus.data.tfl.gov.uk/ (TfL open data). Standard library only.

    python3 build.py [--out public] [--base 20261205]

Writes  <out>/v1/current.json              which base versions are available
        <out>/v1/<base>/<ROUTE>.json       everything the apps need for one route
        <out>/v1/vehicles.json             registration -> fleet number and operator
        <out>/v1/usual.json                the kinds of bus each route normally has

    python3 build.py --sample              note which kinds of bus are on each route now

TfL's live arrivals carry `baseVersion` and `tripId`. `baseVersion` picks the folder and
`tripId` is the journey number in the file. See README.md for the file layout.
"""
import argparse, collections, datetime, io, json, math, os, re, shutil, sys, time
import urllib.error, urllib.parse, urllib.request, zipfile
from html import unescape

BUCKET = "https://s3-eu-west-1.amazonaws.com/ibus.data.tfl.gov.uk/"
FORMAT = 1
IN_SERVICE = 1  # pattern type of a trip the public can ride; the rest are moves to a stand or garage
SEEN = "seen"  # daily counts of the kinds of bus on each route, kept in the repository
SEEN_DAYS, SEEN_ENOUGH = 42, 10
KEEP = 3  # base versions kept online, so a changeover never leaves a phone without its file


def get(path):
    for attempt in range(4):
        try:
            with urllib.request.urlopen(BUCKET + path, timeout=120) as r:
                return r.read()
        except (urllib.error.URLError, TimeoutError, ConnectionError):
            if attempt == 3:
                raise
            time.sleep(3 * (attempt + 1))


def listing(prefix):
    keys, token = [], None
    while True:
        q = {"list-type": "2", "prefix": prefix}
        if token:
            q["continuation-token"] = token
        xml = get("?" + urllib.parse.urlencode(q)).decode()
        keys += [unescape(k) for k in re.findall(r"<Key>([^<]*)</Key>", xml)]
        m = re.search(r"<NextContinuationToken>([^<]*)<", xml)
        if not m:
            return keys
        token = unescape(m[1])


def unzip(path):
    z = zipfile.ZipFile(io.BytesIO(get(path)))
    return {n.split("/")[-1]: z.read(n) for n in z.namelist()}


def tag(body, name):
    m = re.search(rb"<" + name + rb">([^<]*)<", body)
    return unescape(m[1].decode("utf-8")).strip() if m else ""


def records(xml, name):
    """(attributes, body) of each <name ...>...</name>."""
    for m in re.finditer(rb"<" + name + rb" ([^>]*?)(?:/>|>(.*?)</" + name + rb">)", xml, re.S):
        yield {k.decode(): v.decode() for k, v in re.findall(rb'(\w+)="([^"]*)"', m[1])}, m[2] or b""


def same_place(a, b):
    """Do two stops, one from each direction, share a column of the diagram?"""
    if a[6] and a[6] == b[6]:
        return True
    metres = math.hypot((a[4] - b[4]) * 111_320, (a[5] - b[5]) * 69_300)
    plain = [re.sub(r"[^a-z0-9]", "", re.sub("station|stn", "", s[2].lower())) for s in (a, b)]
    if plain[0] == plain[1] and metres <= 400:
        return True
    words = [{w for w in re.split(r"[^a-z0-9]+", s[2].lower()) if len(w) > 2} - COMMON for s in (a, b)]
    return metres <= 140 and bool(words[0] & words[1])


COMMON = set("the and for stn station road street str lane avenue ave bus stop".split())


def columns(out, back):
    """Outbound left to right, inbound right to left, paired where they share a place."""
    back = back[::-1]
    n, m = len(out), len(back)
    best = [[0] * (m + 1) for _ in range(n + 1)]
    same = [[same_place(a, b) for b in back] for a in out]
    for i in range(n - 1, -1, -1):
        for j in range(m - 1, -1, -1):
            best[i][j] = max(best[i + 1][j], best[i][j + 1], best[i + 1][j + 1] + 1 if same[i][j] else 0)
    pairs, i, j = [], 0, 0
    while i < n or j < m:
        if i < n and j < m and same[i][j] and best[i][j] == best[i + 1][j + 1] + 1:
            pairs.append([i, m - 1 - j]); i += 1; j += 1
        elif j == m or (i < n and best[i + 1][j] >= best[i][j + 1]):
            pairs.append([i, -1]); i += 1
        else:
            pairs.append([-1, m - 1 - j]); j += 1
    return pairs


def fleet(base):
    found = {}
    for _, b in records(next(iter(unzip(f"Base_Version_{base}/Vehicle_{base}.zip").values())), b"Vehicle"):
        reg = tag(b, b"Registration_Number").upper().replace(" ", "")
        if reg:
            found[reg] = [tag(b, b"Bonnet_No"), tag(b, b"Operator_Agency")]
    return found


def kind(number):
    """LT of LT123, 12 of 12345: how operators number one kind of bus."""
    m = re.match(r"[A-Za-z]+", number)
    return m[0].upper() if m else number[:2]


def sample(base):
    req = urllib.request.Request("https://api.tfl.gov.uk/Mode/bus/Arrivals?count=2", headers={"User-Agent": "buslive-data"})
    with urllib.request.urlopen(req, timeout=120) as r:
        live = {(a["lineName"].upper(), a["vehicleId"]) for a in json.load(r) if a.get("vehicleId")}
    vehicles, today = fleet(base), datetime.datetime.now(datetime.timezone.utc).date()
    os.makedirs(SEEN, exist_ok=True)
    path = os.path.join(SEEN, f"{today}.json")
    counts = json.load(open(path)) if os.path.exists(path) else {}
    for route, reg in live:
        if vehicles.get(reg, [""])[0]:
            k = kind(vehicles[reg][0])
            counts.setdefault(route, {})[k] = counts.get(route, {}).get(k, 0) + 1
    with open(path, "w") as f:
        json.dump(counts, f, separators=(",", ":"), sort_keys=True)
    for old in sorted(os.listdir(SEEN)):
        if old[:10] < str(today - datetime.timedelta(days=SEEN_DAYS)):
            os.remove(os.path.join(SEEN, old))
    print(f"{len(live)} buses on {len(counts)} routes noted")


def usual():
    """Kinds of bus making up at least 1 in 50 of those seen on a route, once there is enough to go on."""
    days = sorted(os.listdir(SEEN)) if os.path.isdir(SEEN) else []
    totals, seen_on = collections.defaultdict(collections.Counter), collections.Counter()
    for day in days:
        for route, counts in json.load(open(os.path.join(SEEN, day))).items():
            totals[route].update(counts)
            seen_on[route] += 1
    return {"days": len(days), "routes": {
        r: sorted(k for k, n in c.items() if n * 50 >= sum(c.values()))
        for r, c in sorted(totals.items()) if seen_on[r] >= SEEN_ENOUGH and sum(c.values()) >= 100}}


def build(base, out):
    started = time.time()
    root = f"Base_Version_{base}/"
    keys = listing(root)

    # Which public route each contract line runs as: N24 is the night part of route 24.
    # The government's bus feed knows each line by its logical number (route 61 is "25" there).
    service, logical = {}, collections.defaultdict(list)
    for a, b in records(next(iter(unzip(f"{root}Line_{base}.zip").values())), b"Line"):
        service[a["aContract_Line_No"]] = tag(b, b"Service_Line_No").upper()
        number = tag(b, b"Logical_Line_No")
        if number and number not in logical[service[a["aContract_Line_No"]]]:
            logical[service[a["aContract_Line_No"]]].append(number)

    operators = {}
    for a, b in records(next(iter(unzip(f"{root}Operator_{base}.zip").values())), b"Operator"):
        operators[a["aOperator_Code"]] = tag(b, b"Operator_Name")

    destinations = {}
    for a, b in records(next(iter(unzip(f"{root}Destination_{base}.zip").values())), b"Destination"):
        destinations[a["aDestination_Idx"]] = tag(b, b"Long_Destination_Name")

    stops = {}
    for a, b in records(next(iter(unzip(f"{root}Stop_Point_{base}.zip").values())), b"Stop_Point"):
        naptan = tag(b, b"NaPTAN_Code")
        if naptan:
            stops[a["aStop_Point_Idx"]] = [
                naptan, tag(b, b"SMS_Code"), tag(b, b"Stop_Name"), tag(b, b"Point_Letter"),
                float(tag(b, b"Location_Latitude") or 0), float(tag(b, b"Location_Longitude") or 0),
                tag(b, b"Stop_Area"),
            ]

    patterns, position = {}, {}  # position: stop-in-pattern -> place in its pattern
    for key in (k for k in keys if "/Pattern_data_" in k):
        files = unzip(key)
        for name, xml in files.items():
            if name.startswith("Pattern_"):
                for a, b in records(xml, b"Pattern"):
                    line = a["aContract_Line_No"]
                    patterns[a["aPattern_Idx"]] = {
                        "route": service.get(line, line.upper()), "line": line,
                        "d": int(tag(b, b"Direction") or 0), "t": int(tag(b, b"Type") or 0), "s": []}
        for name, xml in files.items():
            if name.startswith("Stop_In_Pattern"):
                for a, b in records(xml, b"Stop_In_Pattern"):
                    p = patterns.get(a["aPattern_Idx"])
                    if p is not None:
                        p["s"].append((int(tag(b, b"Sequence_No")), a["aStop_In_Pattern_Idx"],
                                       a.get("aStop_Point_Idx", ""), a.get("aDestination_Idx", "")))
    for idx, p in patterns.items():
        p["s"].sort()
        for i, (_, sip, _, _) in enumerate(p["s"]):
            position[sip] = (idx, i)

    routes = collections.defaultdict(lambda: {"journeys": [], "profiles": {}, "blocks": {}})
    skipped = collections.Counter()
    for key in (k for k in keys if "/schedule_" in k):
        files = unzip(key)
        blocks, calendar, journeys, waits = {}, collections.defaultdict(list), {}, {}
        for name, xml in sorted(files.items()):
            if name.startswith("Block_CalendarDay"):
                for m in re.finditer(rb'aBlock_Idx="(\d+)" aCalendar_Day="([\d-]+)">\s*<Block_Runs_On_Day>1<', xml):
                    calendar[m[1]].append(m[2].decode())
            elif name.startswith("Block_"):
                for a, b in records(xml, b"Block"):
                    blocks[a["aBlock_Idx"].encode()] = (tag(b, b"Block_No"), tag(b, b"Running_No"), a.get("aOperator_Code", ""))
            elif name.startswith("Journey_Wait_Time"):
                for m in re.finditer(rb'aJourney_Idx="(\d+)" aStop_In_Pattern_Idx="(\d+)">\s*<Wait_Time>(\d+)<', xml):
                    waits.setdefault(m[1], {})[m[2].decode()] = int(m[3])
            elif re.match(r"Journey_[A-Z]+_\d+\.xml", name):
                for m in re.finditer(rb'<Journey aJourney_Idx="(\d+)" aPattern_Idx="(\d+)" aBlock_Idx="(\d+)">(.*?)</Journey>', xml, re.S):
                    journeys[m[1]] = (m[2].decode(), m[3], tag(m[4], b"Trip_No_LBSL"), int(tag(m[4], b"Start_Time")))

        def finish(j, legs):
            if j is None or j not in journeys:
                return
            pattern, block, trip, start = journeys.pop(j)
            p = patterns.get(pattern)
            days = calendar.get(block)
            if p is not None and p["t"] != IN_SERVICE:
                skipped["not in service"] += 1
                return
            if p is None or not days or block not in blocks:
                skipped["no pattern, block or day"] += 1
                return
            n = len(p["s"])
            if len(legs) != n - 1:
                skipped["incomplete times"] += 1
                return
            # Only places the public can board; garage and timing points keep their driving time.
            wait, clock, times = waits.get(j, {}), 0, []
            for i, (_, sip, stop, _) in enumerate(p["s"]):
                held = wait.get(sip, 0)
                if stop in stops:
                    times.append(clock + held if i == 0 else clock)
                clock += held + legs.get(i, 0)
            if len(times) < 2:
                skipped["not in service"] += 1
                return
            r = routes[p["route"]]
            profile = r["profiles"].setdefault(tuple(times), len(r["profiles"]))
            r["blocks"][block] = (*blocks[block], tuple(sorted(days)))
            r["journeys"].append((int(j), pattern, block, trip, start, profile))

        current, legs = None, {}
        for name in sorted(n for n in files if n.startswith("Journey_Drive_Time")):
            for m in re.finditer(rb'aJourney_Idx="(\d+)" aStop_In_Pattern_From_Idx="(\d+)" aStop_In_Pattern_To_Idx="\d+">\s*<Drive_Time>(\d+)<', files[name]):
                if m[1] != current:
                    finish(current, legs)
                    current, legs = m[1], {}
                where = position.get(m[2].decode())
                if where:
                    legs[where[1]] = int(m[3])
        finish(current, legs)
        skipped["no times at all"] += len(journeys)
        print(f"  {key.split('/')[1]:3} done, {time.time() - started:.0f}s", flush=True)

    folder = os.path.join(out, "v1", base)
    shutil.rmtree(folder, ignore_errors=True)
    os.makedirs(folder)
    total = count = 0
    for route, r in sorted(routes.items()):
        if not re.fullmatch(r"[A-Z0-9]+", route):
            skipped["odd route name"] += len(r["journeys"])
            continue
        stop_ix, pattern_ix, block_ix, calendar_ix, operator_ix = {}, {}, {}, {}, {}
        pats, blks = [], []
        for _, pattern, block, *_ in sorted(r["journeys"]):
            if pattern not in pattern_ix:
                pattern_ix[pattern] = len(pats)
                p = patterns[pattern]
                served = [(s, d) for _, _, s, d in p["s"] if s in stops]
                # The blind can show places on the way first; the last one is where the bus ends up.
                pats.append([p["d"], [stop_ix.setdefault(s, len(stop_ix)) for s, _ in served],
                             next((destinations.get(d, "") for _, d in reversed(served) if d), "")])
            if block not in block_ix:
                block_ix[block] = len(blks)
                no, running, op, days = r["blocks"][block]
                blks.append([no, running, operator_ix.setdefault(op, len(operator_ix)), calendar_ix.setdefault(days, len(calendar_ix))])
        profiles = [None] * len(r["profiles"])
        for times, i in r["profiles"].items():  # gaps between stops are smaller than running totals
            profiles[i] = [times[0]] + [b - a for a, b in zip(times, times[1:])]
        # The diagram follows each direction's busiest pattern, the longer one if two tie.
        runs, main = collections.Counter(), {}
        for _, pattern, block, *_ in r["journeys"]:
            runs[pattern_ix[pattern]] += len(r["blocks"][block][3])
        for i, n in sorted(runs.items()):
            d = pats[i][0]
            if d in (1, 2) and (d not in main or (n, len(pats[i][1])) > (runs[main[d]], len(pats[main[d]][1]))):
                main[d] = i
        ahead, back = (pats[main[d]][1] if d in main else [] for d in (1, 2))
        listed = [stops[s] for s in stop_ix]
        pairs = columns([listed[s] for s in ahead], [listed[s] for s in back])
        doc = {
            "v": FORMAT, "base": base, "route": route, "lines": logical.get(route, []),
            "stops": listed,
            "columns": [[ahead[a] if a >= 0 else -1, back[b] if b >= 0 else -1] for a, b in pairs],
            "patterns": pats, "profiles": profiles,
            "operators": [operators.get(o, o) for o in operator_ix],
            "calendars": [list(c) for c in calendar_ix],
            "blocks": blks,
            "journeys": [[j, pattern_ix[p], block_ix[b], int(t or 0), s, q] for j, p, b, t, s, q in sorted(r["journeys"])],
        }
        data = json.dumps(doc, separators=(",", ":"), ensure_ascii=False).encode()
        with open(os.path.join(folder, route + ".json"), "wb") as f:
            f.write(data)
        total += len(data)
        count += len(doc["journeys"])
    print(f"{base}: {len(routes)} routes, {count:,} journeys, {total / 1e6:.1f} MB, skipped {dict(skipped)}, {time.time() - started:.0f}s")
    if len(routes) < 500 or count < 250_000:
        sys.exit("Far fewer routes than London runs. Nothing published.")


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--out", default="public")
    ap.add_argument("--base", action="append", help="build only this version")
    ap.add_argument("--sample", action="store_true", help="note the kinds of bus out now, build nothing")
    ap.add_argument("--versions", action="store_true", help="print the versions TfL has out, build nothing")
    args = ap.parse_args()
    xml = get("Base_Version.xml").decode()
    current = re.search(r"<Base_Version>(\d+)<", xml)[1]
    folders = sorted({k.split("/")[0][13:] for k in listing("Base_Version_2") if "/" in k})
    wanted = args.base or [b for b in folders if b <= current][-KEEP:] + [b for b in folders if b > current]
    if args.sample:
        sample(current)
        return
    if args.versions:
        print(json.dumps({"current": current, "bases": wanted}))
        return
    have = os.path.join(args.out, "v1")
    for base in wanted:
        if args.base or not os.path.isdir(os.path.join(have, base)):
            build(base, args.out)
    kept = sorted(b for b in os.listdir(have) if b.isdigit())
    for old in kept:
        if not args.base and old not in wanted:
            shutil.rmtree(os.path.join(have, old))
    for name, data in (("vehicles", fleet(current)), ("usual", usual())):
        with open(os.path.join(have, name + ".json"), "w") as f:
            json.dump(data, f, separators=(",", ":"), ensure_ascii=False)
    info = {"v": FORMAT, "current": current, "bases": sorted(b for b in os.listdir(have) if b.isdigit()),
            "from": re.search(r"<Valid_From>([^<]*)<", xml)[1], "to": re.search(r"<Valid_To>([^<]*)<", xml)[1]}
    with open(os.path.join(have, "current.json"), "w") as f:
        json.dump(info, f)
    print(info)


if __name__ == "__main__":
    main()
