#!/usr/bin/env python3
"""Posts one Discord message per mod for a Publish run (called by the announce job in publish.yml).

Input: a folder with one JSON file per published target (written by the publish jobs):
  {mod, branch, version, title, type, game_versions[], modrinth_id, curseforge_id, modrinth_url,
   curseforge_url, repo, changelog}
Environment: DISCORD_WEBHOOK (without it nothing is posted, only printed), DRY=1 prints the payload,
RELEASE_NOTES (JSON {"Mod x.y.z": Markdown}, from mc-release): the text of the message. Without an entry
for the mod and version the message shows the changelog of the newest file.
"""
import glob
import json
import os
import re
import sys
import time
import urllib.request

COLORS = {"release": 0x2ECC71, "beta": 0xF1C40F, "alpha": 0xE74C3C}
UA = {"User-Agent": "MC-Mods-Pete/mod-release"}


def get_json(url):
    req = urllib.request.Request(url, headers=UA)
    with urllib.request.urlopen(req, timeout=20) as r:
        return json.load(r)


def vkey(v):
    return [int(x) if x.isdigit() else x for x in re.split(r"[.\-]", v)]


_cfwidget = {}


def cfwidget(cf_id):
    """CurseForge project data from api.cfwidget.com (public, no key), {} if not readable."""
    if cf_id and cf_id not in _cfwidget:
        try:
            _cfwidget[cf_id] = get_json(f"https://api.cfwidget.com/{cf_id}")
        except Exception as e:
            print(f"! CurseForge project not readable: {e}")
            _cfwidget[cf_id] = {}
    return _cfwidget.get(cf_id, {}) if cf_id else {}


def total_downloads(proj, cf_id):
    """(label, number): Modrinth + CurseForge downloads, CurseForge via api.cfwidget.com (public, no key).
    If only one side is readable, the label says which. None if nothing is readable."""
    sources, total = [], 0
    if isinstance(proj.get("downloads"), int):
        total += proj["downloads"]; sources.append("Modrinth")
    if cf_id:
        try:
            total += int(cfwidget(cf_id)["downloads"]["total"]); sources.append("CurseForge")
        except Exception as e:
            print(f"! CurseForge downloads not readable: {e}")
    if not sources:
        return None
    return ("Total Downloads" if len(sources) == 2 else f"Downloads ({sources[0]})"), total


def label(item):
    """'Fabric 26.1.2' from the title '1.1.1 (Fabric 26.1.2)'."""
    m = re.search(r"\(([^)]*)\)\s*$", item["title"])
    return m.group(1) if m else item["branch"]


def mc_text(versions):
    vs = sorted(set(versions), key=vkey)
    return ", ".join(vs) if vs else "?"


def cut(text, limit):
    return text if len(text) <= limit else text[: limit - 1].rstrip() + "…"


def file_line(i):
    """**Fabric 26.1.2** (26.1–26.3) · [CurseForge](…) · [Modrinth](…)"""
    lab = label(i)
    mc = lab.split()[-1]
    gv = sorted(set(i["game_versions"]), key=vkey)
    line = f"**{lab}**" + (f" ({gv[0]}–{gv[-1]})" if gv and gv != [mc] else "")
    for name, key in (("CurseForge", "curseforge_url"), ("Modrinth", "modrinth_url")):
        if i.get(key):
            line += f" · [{name}]({i[key]})"
    return line



NOTE_PER_FILE = "*Details per version: see the changelog of each file on Modrinth or CurseForge.*"


def release_notes():
    """RELEASE_NOTES (set by mc-release through the workflow input "notes"): JSON {"Mod x.y.z": Markdown},
    the section x.y.z of changelog.txt in the mod root (notes repo in Forgejo)."""
    try:
        notes = json.loads(os.environ.get("RELEASE_NOTES") or "{}")
        return notes if isinstance(notes, dict) else {}
    except ValueError:
        print("! RELEASE_NOTES is not valid JSON, ignored")
        return {}


def message_changelog(mod, items):
    """Text of the Discord message: the release notes of the mod root if mc-release passed them,
    otherwise the changelog of the newest file (items are sorted by Minecraft version), with a hint
    if the files have different changelogs."""
    version = items[0]["version"].split("-")[0]
    text = (release_notes().get(f"{mod} {version}") or "").strip()
    if text:
        return text
    logs = [i.get("changelog", "").strip() for i in items]
    newest = next((log for log in reversed(logs) if log), "")
    if newest and len({log for log in logs if log}) > 1:
        return f"{newest}\n\n{NOTE_PER_FILE}"
    return newest


def embed_for(mod, items):
    # sorted by Minecraft version, then loader: Fabric 1.20.1, Forge 1.20.1, NeoForge 1.21.1, Fabric 26.1.2, …
    items.sort(key=lambda i: (vkey(label(i).split()[-1]), label(i).split()[0]))
    first = items[0]
    short = first["title"].split(" (")[0]
    proj = {}
    try:
        proj = get_json(f"https://api.modrinth.com/v2/project/{first['modrinth_id']}")
    except Exception as e:  # the message still works without it
        print(f"! Modrinth project not readable: {e}")
    # Modrinth project not public yet (in review): title and icon from CurseForge
    cf_info = {} if proj.get("title") and proj.get("icon_url") else cfwidget(first.get("curseforge_id"))
    name = proj.get("title") or cf_info.get("title") or mod
    icon = proj.get("icon_url") or cf_info.get("thumbnail")
    # links only to platforms that have files of this version (e.g. no Modrinth while its project is in review)
    has_mr = any(i.get("modrinth_url") for i in items)
    mr_project = f"https://modrinth.com/mod/{proj.get('slug') or first['modrinth_id']}" if has_mr else ""
    cf_project = next((i["curseforge_url"].split("/files/")[0] for i in items if i.get("curseforge_url")), "")
    platforms = " and ".join(p for p, ok in (("CurseForge", cf_project), ("Modrinth", mr_project)) if ok)

    # one line per file. Discord: 4096 characters per embed text, 6000 for the whole message.
    # Many files (e.g. 21) do not fit next to the changelog: then the list gets its own embed below.
    lines = [file_line(i) for i in items]
    while len(lines) > 1 and sum(len(x) + 1 for x in lines) > 4000:
        lines = lines[:-2] + [f"… and {len(items) - len(lines) + 2} more files"]
    files_text = "**Files**\n" + "\n".join(lines)
    info = ["━━━━━━━"]
    downloads = total_downloads(proj, first.get("curseforge_id"))
    if downloads:
        info.append(f"**{downloads[0]}**: {downloads[1]:,}")
    info.append(f"**Type**: {first['type'].upper()}")
    info_text = "\n".join(info)
    log = message_changelog(mod, items)
    separate = len(files_text) + len(info_text) + len(log) > 3900
    budget = 3900 - len(info_text) - (0 if separate else len(files_text))
    if separate:   # whole message max 6000: links, title and files list come first
        budget = min(budget, 5600 - len(files_text) - len(info_text) - 400)
    changelog = cut(log or "No changelog.", max(budget, 200))
    fields = []
    links = []
    if cf_project:
        links.append(f"[CurseForge]({cf_project})")
    if mr_project:
        links.append(f"[Modrinth]({mr_project})")
    links.append(f"[Source Code](https://github.com/{first['repo']})")
    fields.append({"name": "Links", "value": " | ".join(links), "inline": False})

    files = "file" if len(items) == 1 else "files"
    embed = {
        "title": cut(f"New {name} {first['type'].upper()}: {short}", 256),
        "url": mr_project or cf_project or f"https://github.com/{first['repo']}",
        # blank line before the separator, otherwise Markdown appends it to the last list item
        "description": f"{changelog}\n\n{info_text}" + ("" if separate else f"\n\n{files_text}"),
        "color": COLORS.get(first["type"], COLORS["release"]),
        "fields": fields,
        "footer": {"text": f"{len(items)} {files} · {platforms or 'GitHub'}"},
        "timestamp": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
    }
    if icon:
        embed["thumbnail"] = {"url": icon}
    if not separate:
        return [embed]
    footer = embed.pop("footer"); stamp = embed.pop("timestamp")
    return [embed, {"description": files_text, "color": embed["color"], "footer": footer, "timestamp": stamp}]


def main(folder):
    items = []
    for f in sorted(glob.glob(os.path.join(folder, "**", "*.json"), recursive=True)):
        items.append(json.load(open(f)))
    if not items:
        print("nothing was published, no message")
        return 0
    by_mod = {}
    for i in items:
        by_mod.setdefault(i["mod"], []).append(i)
    hook = os.environ.get("DISCORD_WEBHOOK", "")
    for mod, its in sorted(by_mod.items()):
        payload = {"embeds": embed_for(mod, its), "allowed_mentions": {"parse": []}}
        if os.environ.get("DRY") or not hook:
            if not hook:
                print("::notice::secret DISCORD_WEBHOOK not set, message only printed")
            print(json.dumps(payload, indent=2))
            continue
        req = urllib.request.Request(hook + ("&" if "?" in hook else "?") + "wait=true",
                                     data=json.dumps(payload).encode(), method="POST",
                                     headers={**UA, "Content-Type": "application/json"})
        with urllib.request.urlopen(req, timeout=20) as r:
            print(f"posted {mod} ({len(its)} files): HTTP {r.status}")
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1] if len(sys.argv) > 1 else "announce"))
