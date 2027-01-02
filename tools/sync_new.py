"""Find new Taarak Mehta uploads on YouTube and add them to the guide (data/live.json).

Run from the project folder:   python tools/sync_new.py            (add --deep 150 to look further back, needs yt-dlp;
                                                                    add --dry to print what it would do and save nothing)

What it reads: the upload feeds of the official show channel, Sony SAB and Sony PAL, and the same channels' public
upload pages, which list about 100 videos and still answer when the feeds do not (see tools/live_common.py).
What it does with an upload whose title names an episode number:
  * a full-length video (15+ minutes) of an episode the guide already has  -> one more place to watch it; it becomes the
    main link only when the episode had no full-length link
  * the official "NEW! Ep 4877 - ..." video of an episode the guide does not have yet -> a new episode: number, the
    channel's own title, the synopsis from the description, the air date, who is in it, and the 10-minute highlights
    video (marked as highlights: the channels put the full episode up about a month later)
  * the Sony SAB "... | Full Episode 4877 | 25 Nov 2026" video, when it arrives -> the full-length link takes over and
    the title and synopsis switch to Sony's English ones
Everything else (Shorts, precaps, "coming up next", compilations, clips without a number) is left out.
"""
import os, sys
from concurrent.futures import ThreadPoolExecutor

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import live_common as C
from characters import detect_cast

LABEL = {c["key"]: c["label"] for c in C.CHANNELS}
ORDER = {"official": 0, "sab": 1, "pal": 2}
MAX_LOOKUPS = 60  # video pages read per run, to stay gentle


def own_text(live, n, kind, title, synopsis):
    """Both channels sometimes paste one day's text under the next day's highlights. Text another new episode already
    has is dropped (better no story than the wrong one); a full episode's text is always taken."""
    if kind == "full":
        return title, synopsis
    others = [e for k, e in live["episodes"].items() if int(k) != n]
    return ("" if any(e["title"] == title for e in others) else title,
            "" if any(e["synopsis"] == synopsis for e in others) else synopsis)


def fill_gaps(live, feeds):
    """A video found on an upload page comes without its description. When the feed (which has it) lists the same video
    later, complete the episode: synopsis, air date, and Sony's English title. Returns the numbers."""
    owner = {x["id"]: (int(n), x["kind"]) for n, xs in live["links"].items() if n in live["episodes"] for x in xs}
    done = []
    for key, items in feeds.items():
        for it in items or []:
            if it["id"] not in owner or not (it.get("desc") or it.get("published")):
                continue
            n, kind = owner[it["id"]]
            ep, was = live["episodes"][str(n)], dict(live["episodes"][str(n)])
            title, synopsis = own_text(live, n, kind, *C.synopsis_from(key, it.get("desc") or "", n))
            if key == "sab" and (title or synopsis) and (kind == "full" or not C.full_links(None, live, n)):
                ep["title"], ep["synopsis"] = title or ep["title"], synopsis or ep["synopsis"]
            elif synopsis and not ep["synopsis"]:
                ep["synopsis"] = synopsis
            if not ep["aired"] and kind == "highlights":
                ep["aired"] = C.aired_from_published(it.get("published") or "")
            if ep != was:
                ep["cast"] = detect_cast(ep["title"] + " " + ep["synopsis"])
                done.append(n)
    return done


def read_channel(ch, deep=0):
    """-> (uploads, could the channel be read at all). Feed entries first: they carry the description and the time."""
    fed = C.feed(ch["id"])
    pages = C.page_uploads(ch["id"])
    items, secs = list(fed or []), {i["id"]: i["seconds"] for i in pages}
    for more in [pages] + ([C.deep_list(ch["id"], deep)] if deep else []):
        have = {i["id"] for i in items}
        items += [i for i in more if i["id"] not in have]
    for it in items:
        if not it.get("seconds") and secs.get(it["id"]):
            it["seconds"] = secs[it["id"]]
    print("%-16s %3d uploads read (feed %s, pages %d), length known for %d" % (
        ch["label"], len(items), "no answer" if fed is None else len(fed), len(pages), sum(1 for i in items if i.get("seconds"))))
    return items, fed is not None or bool(pages)


def sync(base, live, state, feeds, info=C.video_info, day=None):
    """feeds: {channel key: [{"id", "title", "desc", "published", "seconds"?}, ...]}. Changes `live` and `state` in place.
    Returns the list of changes, as sentences."""
    day = day or C.today()
    eps = {e["n"]: e for e in base["episodes"]}
    text_of = {n: e["title"] + " " + (e.get("synopsis") or "") for n, e in eps.items()}
    for n, e in live["episodes"].items():
        text_of[int(n)] = e["title"] + " " + (e.get("synopsis") or "")
    known = set(C.all_links(base, live)) | set(live["dead"])
    top = max(list(eps) + [int(n) for n in live["episodes"]])
    changes, lookups = [], 0

    todo = []
    for key, items in feeds.items():
        for it in items or []:
            if it["id"] in known or it["id"] in state["seen"]:
                continue
            p = C.parse_title(key, it["title"])
            if p:
                todo.append((p["n"], ORDER[key], key, it, p))
    todo.sort(key=lambda x: x[:2])

    for n, _, key, it, p in todo:
        vid = it["id"]
        if vid in known:
            continue
        is_new = n not in eps
        if is_new and str(n) not in live["episodes"] and not (key in ("official", "sab") and top < n <= top + C.NEW_AHEAD):
            continue  # a number the guide has never heard of and that is not "the next ones": most likely not an episode number
        if lookups >= MAX_LOOKUPS:
            break
        seconds, desc, published = it.get("seconds") or 0, it.get("desc") or "", it.get("published") or ""
        if not seconds or not desc:
            lookups += 1
            got = info(vid)
            seconds, desc, published = seconds or got["seconds"], desc or got["desc"], published or got["published"]
        kind = C.decide_kind(p, seconds)
        if not kind:
            if seconds:  # really too short or too long: never look at it again. No length read = try again next run.
                state["seen"][vid] = day
            continue
        minutes = round(seconds / 60) if seconds else 0
        sab_title, synopsis = C.synopsis_from(key, desc, n)
        link = {"id": vid, "label": LABEL[key], "kind": kind, "minutes": minutes, "added": day}

        if not is_new:
            has_full = bool(C.full_links(eps[n], live, n))
            mine = live["links"].setdefault(str(n), [])
            if kind == "highlights":
                if has_full or any(x["kind"] == "highlights" and x["label"] == link["label"] for x in mine):
                    state["seen"][vid] = day
                    if not mine:
                        del live["links"][str(n)]
                    continue
            elif C.story_verdict(p["name"] + " " + synopsis, n, text_of) == "shifted":
                link["check"] = 1
            mine.append(link)
            known.add(vid)
            changes.append("Episode %d: %s from %s added%s" % (
                n, "full-length link" if kind == "full" else "highlights", LABEL[key],
                "" if has_full or kind != "full" else " (now the main link)"))
            continue

        sab_title, synopsis = own_text(live, n, kind, sab_title, synopsis)
        ep = live["episodes"].get(str(n))
        fresh = ep is None
        if fresh:
            ep = live["episodes"][str(n)] = {"title": "", "synopsis": "", "aired": "", "cast": [], "added": day}
            top = max(top, n)
        placeholder = not ep["title"] or ep["title"] == "Episode %d" % n
        # Sony's text is trusted from day one, highlights included: it names its episode number, while the official channel
        # often repeats one synopsis for several days
        if key == "sab" and (kind == "full" or not C.full_links(None, live, n)) and (sab_title or synopsis or (kind == "full" and p["name"])):
            ep["title"] = sab_title or p["name"] or ep["title"]  # Sony's English title, the same wording as the rest of the guide
            if synopsis:
                ep["synopsis"] = synopsis
        else:
            if placeholder and p["name"]:
                ep["title"] = p["name"]
            if not ep["synopsis"] and synopsis:
                ep["synopsis"] = synopsis
        if not ep["title"]:
            ep["title"] = "Episode %d" % n
        if not ep["aired"]:
            ep["aired"] = p["aired"] or (C.aired_from_published(published) if kind == "highlights" else "")
        ep["cast"] = detect_cast(ep["title"] + " " + ep["synopsis"])
        text_of[n] = ep["title"] + " " + ep["synopsis"]
        live["links"].setdefault(str(n), []).append(link)
        known.add(vid)
        changes.append(("New episode %d added: %s (%s from %s)" if fresh else "Episode %d: %s (%s from %s) added") % (
            n, ep["title"], "full-length link" if kind == "full" else "highlights", LABEL[key]))

    for n in fill_gaps(live, feeds):
        changes.append("Episode %d: synopsis or air date completed" % n)
    for c in changes:
        C.log(state, c)
    if changes:
        live["updated"] = C.stamp()
    return changes


def main():
    deep = int(sys.argv[sys.argv.index("--deep") + 1]) if "--deep" in sys.argv else 0
    dry = "--dry" in sys.argv
    base, live, state = C.load_base(), C.load_live(), C.load_state()
    feeds, failed = {}, []
    with ThreadPoolExecutor(len(C.CHANNELS)) as pool:
        got = list(pool.map(lambda ch: read_channel(ch, deep), C.CHANNELS))
    for ch, (items, ok) in zip(C.CHANNELS, got):
        feeds[ch["key"]] = items
        if not ok:
            failed.append(ch["label"])
    size = lambda: (len(live["links"]), len(live["episodes"]), len(state["seen"]), dict(state["trouble"]))
    before = size()
    changes = sync(base, live, state, feeds)
    print("%d change(s)" % len(changes))
    ring = C.alarm(state, "reading the channels", len(failed) == len(C.CHANNELS))
    if not dry and (changes or before != size() or not os.path.exists(C.LIVE)):
        C.save_json(C.LIVE, live)
        C.save_json(C.STATE, state)
    if failed:
        print("could not read:", ", ".join(failed))
    if ring:
        sys.exit(2)  # nothing could be read for a whole day: make the run show as failed


if __name__ == "__main__":
    main()
