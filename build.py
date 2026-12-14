#!/usr/bin/env python3
"""Turns TfL's published iBus schedules into one small file per bus route.

Source: https://ibus.data.tfl.gov.uk/ (TfL open data). Standard library only.

    python3 build.py [--out public] [--base 20261205]

Writes  <out>/v1/current.json              which base versions are available
        <out>/v1/<base>/<ROUTE>.json       everything the apps need for one route

TfL's live arrivals carry `baseVersion` and `tripId`. `baseVersion` picks the folder and
`tripId` is the journey number in the file. See README.md for the file layout.
"""
import argparse, collections, datetime, io, json, os, re, shutil, sys, time
import urllib.error, urllib.parse, urllib.request, zipfile
from html import unescape

BUCKET = "https://s3-eu-west-1.amazonaws.com/ibus.data.tfl.gov.uk/"
FORMAT = 1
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
                pats.append([p["d"], p["t"], [stop_ix.setdefault(s, len(stop_ix)) for s, _ in served],
                             next((destinations.get(d, "") for _, d in served if d), "")])
            if block not in block_ix:
                block_ix[block] = len(blks)
                no, running, op, days = r["blocks"][block]
                blks.append([no, running, operator_ix.setdefault(op, len(operator_ix)), calendar_ix.setdefault(days, len(calendar_ix))])
        profiles = [None] * len(r["profiles"])
        for times, i in r["profiles"].items():  # gaps between stops are smaller than running totals
            profiles[i] = [times[0]] + [b - a for a, b in zip(times, times[1:])]
        doc = {
            "v": FORMAT, "base": base, "route": route, "lines": logical.get(route, []),
            "stops": [stops[s] for s in stop_ix],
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
    if len(routes) < 500 or count < 300_000:
        sys.exit("Far fewer routes than London runs. Nothing published.")


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--out", default="public")
    ap.add_argument("--base", action="append", help="build only this version")
    ap.add_argument("--versions", action="store_true", help="print the versions TfL has out, build nothing")
    args = ap.parse_args()
    xml = get("Base_Version.xml").decode()
    current = re.search(r"<Base_Version>(\d+)<", xml)[1]
    folders = sorted({k.split("/")[0][13:] for k in listing("Base_Version_2") if "/" in k})
    wanted = args.base or [b for b in folders if b <= current][-KEEP:] + [b for b in folders if b > current]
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
    info = {"v": FORMAT, "current": current, "bases": sorted(b for b in os.listdir(have) if b.isdigit()),
            "from": re.search(r"<Valid_From>([^<]*)<", xml)[1], "to": re.search(r"<Valid_To>([^<]*)<", xml)[1]}
    with open(os.path.join(have, "current.json"), "w") as f:
        json.dump(info, f)
    print(info)


if __name__ == "__main__":
    main()
