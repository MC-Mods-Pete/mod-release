#!/usr/bin/env python3
"""Adds a Minecraft version to releases that are already published on Modrinth and CurseForge.

  add-game-version.py MODS_JSON GAME_VERSION [--base VERSION] [--mod MOD]... [--apply]

MODS_JSON     mods.yml as JSON (yq -o json . mods.yml)
GAME_VERSION  the new Minecraft release, e.g. 26.4.1 (must be a release in Mojang's version list)
--base        only releases that already list this version get the new one
              (default: GAME_VERSION without its last part, 26.4.1 -> 26.4)
--mod         only these mods (repeatable, default: all mods in mods.yml)
--apply       really change something (default: dry run, only show)

Per mod and loader the NEWEST Modrinth version that lists BASE (or already GAME_VERSION) is taken.
It gets GAME_VERSION only if the jar's own Minecraft range allows it (same rules as
check-game-versions.py: ">=26.4" yes, ">=26.4 <26.4.1" no). Older releases are left alone.
Each site is checked on its own, so a version that was already added by hand is skipped there.

Modrinth: PATCH /v2/version/{id} with the old game versions plus the new one.
CurseForge: the file is found through the release tag v<version> (link in the tag message, written
by publish.yml). Its current game versions come from api.cfwidget.com; the complete list plus the
new version is turned into game version IDs (GET /api/game/versions and /api/game/version-types)
and goes to POST /api/projects/{id}/update-file as gameVersions (the list replaces the file's list,
so nothing is sent if a name cannot be matched). Releases without a tag
(published by hand) or not yet visible on cfwidget are reported, CurseForge is then done by hand.

Environment: MODRINTH_TOKEN and CURSEFORGE_TOKEN (only with --apply), GH_TOKEN (optional, for reading
tags through the GitHub API), MC_VERSIONS_MANIFEST (as for check-game-versions.py).
Exit 1 if something that should have been changed failed.
"""
import importlib.util
import json
import os
import re
import sys
import tempfile
import time
import urllib.error
import urllib.request
import uuid
from pathlib import Path

UA = {"User-Agent": "MC-Mods-Pete/mod-release (add-game-version)"}
MODRINTH = "https://api.modrinth.com/v2"
CF_UPLOAD = "https://minecraft.curseforge.com/api"
CFWIDGET = "https://api.cfwidget.com"
GITHUB = "https://api.github.com"

spec = importlib.util.spec_from_file_location("cgv", Path(__file__).with_name("check-game-versions.py"))
cgv = importlib.util.module_from_spec(spec)
spec.loader.exec_module(cgv)


def request(url, method="GET", data=None, headers=None, raw=False):
    req = urllib.request.Request(url, method=method, data=data, headers={**UA, **(headers or {})})
    with urllib.request.urlopen(req, timeout=60) as r:
        body = r.read()
    return body if raw else (json.loads(body) if body.strip() else None)


def gh_headers():
    tok = os.environ.get("GH_TOKEN", "")
    return {"Accept": "application/vnd.github+json", **({"Authorization": f"Bearer {tok}"} if tok else {})}


def tag_message(repo, tag):
    """Message of an annotated tag in the GitHub repo, '' if the tag is missing or lightweight."""
    try:
        ref = request(f"{GITHUB}/repos/{repo}/git/ref/tags/{tag}", headers=gh_headers())
    except urllib.error.HTTPError as e:
        if e.code == 404:
            return ""
        raise
    obj = ref.get("object") or {}
    if obj.get("type") != "tag":
        return ""
    return request(f"{GITHUB}/repos/{repo}/git/tags/{obj['sha']}", headers=gh_headers()).get("message", "")


def jar_allows(url, version):
    """(True/False/None, text). None = range not readable."""
    with tempfile.TemporaryDirectory() as tmp:
        jar = os.path.join(tmp, "mod.jar")
        with open(jar, "wb") as f:
            f.write(request(url, raw=True))
        kind, req = cgv.jar_requirement(jar)
    if not kind:
        return None, "no Minecraft dependency in the jar"
    if "${" in json.dumps(req):
        return None, f"unresolved placeholder in the jar: {req}"
    shown = json.dumps(req) if kind == "fabric" else req
    ok = cgv.fabric_allows(req, version) if kind == "fabric" else cgv.maven_allows(req, version)
    return ok, f"jar requires minecraft {shown}"


def multipart(fields):
    boundary = uuid.uuid4().hex
    parts = []
    for name, value in fields.items():
        parts.append(f'--{boundary}\r\nContent-Disposition: form-data; name="{name}"\r\n'
                     f'Content-Type: application/json\r\n\r\n{value}\r\n')
    parts.append(f"--{boundary}--\r\n")
    return "".join(parts).encode(), f"multipart/form-data; boundary={boundary}"


def newest_per_loader(versions, base, new):
    groups = {}
    for v in versions:
        gv = v.get("game_versions") or []
        if base not in gv and new not in gv:
            continue
        key = ",".join(sorted(v.get("loaders") or []))
        if key not in groups or v["date_published"] > groups[key]["date_published"]:
            groups[key] = v
    return [groups[k] for k in sorted(groups)]


def do_modrinth(v, new, apply):
    gv = v.get("game_versions") or []
    if new in gv:
        print(f"    Modrinth:   = {new} already set")
        return True
    if not apply:
        print(f"    Modrinth:   ~ would add {new}")
        return True
    tok = os.environ.get("MODRINTH_TOKEN", "")
    if not tok:
        print("    Modrinth:   ! MODRINTH_TOKEN missing")
        return False
    try:
        request(f"{MODRINTH}/version/{v['id']}", method="PATCH",
                data=json.dumps({"game_versions": gv + [new]}).encode(),
                headers={"Authorization": tok, "Content-Type": "application/json"})
    except urllib.error.HTTPError as e:
        print(f"    Modrinth:   ! HTTP {e.code}: {e.read().decode(errors='replace')[:300]}")
        return False
    print(f"    Modrinth:   + {new} added")
    return True


_CF_IDS = None


def cf_version_ids(tok):
    """{lower name: [(id, type slug), ...]} of all CurseForge game versions for Minecraft."""
    global _CF_IDS
    if _CF_IDS is None:
        h = {"X-Api-Token": tok}
        types = {t["id"]: (t.get("slug") or "").lower() for t in request(f"{CF_UPLOAD}/game/version-types", headers=h)}
        ids = {}
        for g in request(f"{CF_UPLOAD}/game/versions", headers=h):
            ids.setdefault(str(g["name"]).strip().lower(), []).append((g["id"], types.get(g.get("gameVersionTypeID"), "")))
        _CF_IDS = ids
    return _CF_IDS


def cf_resolve(names, tok):
    """Game version IDs for the names, or (None, problem)."""
    ids, out = cf_version_ids(tok), []
    for name in names:
        cands = ids.get(name.strip().lower(), [])
        if len(cands) > 1:
            n = name.strip().lower()
            if re.match(r"^\d+\.\d+", n):
                want = lambda slug: slug.startswith("minecraft")
            elif n in ("fabric", "forge", "neoforge", "quilt", "rift", "liteloader"):
                want = lambda slug: "modloader" in slug or "loader" in slug
            elif n in ("client", "server"):
                want = lambda slug: "environment" in slug
            elif n.startswith("java"):
                want = lambda slug: slug.startswith("java")
            else:
                want = lambda slug: False
            cands = [c for c in cands if want(c[1])] or cands
        if len(cands) != 1:
            return None, f"game version {name!r} {'unknown' if not cands else 'ambiguous ' + str(cands)}"
        out.append(cands[0][0])
    return out, ""


def do_curseforge(cfg, v, new, apply, cfwidget, cf_error=""):
    cf_id = str(cfg.get("curseforge") or "")
    if not cf_id:
        print("    CurseForge: - no curseforge id in mods.yml")
        return True
    tag = f"v{v['version_number']}"
    msg = tag_message(cfg["repo"], tag)
    m = re.search(r"CurseForge: \S*/files/(\d+)", msg)
    if not m:
        print(f"    CurseForge: ! no CurseForge link in tag {tag} (published by hand?), add {new} by hand")
        return True
    file_id = int(m.group(1))
    if cfwidget is None:
        print(f"    CurseForge: ! api.cfwidget.com not readable ({cf_error}), add {new} by hand or try again later")
        return True
    f = next((x for x in cfwidget.get("files", []) if int(x.get("id", 0)) == file_id), None)
    if not f:
        print(f"    CurseForge: ! file {file_id} not (yet) on api.cfwidget.com, try again later or add it by hand")
        return True
    names = list(f.get("versions") or [])
    if new in names:
        print(f"    CurseForge: = {new} already set (file {file_id})")
        return True
    if not names:
        print(f"    CurseForge: ! no game versions known for file {file_id}, add it by hand")
        return True
    tok = os.environ.get("CURSEFORGE_TOKEN", "")
    gv, problem = None, "CURSEFORGE_TOKEN missing"
    if tok:
        try:
            gv, problem = cf_resolve(names + [new], tok)
        except urllib.error.HTTPError as e:
            problem = f"game version list: HTTP {e.code} {e.read().decode(errors='replace')[:200]}"
        except Exception as e:
            problem = f"game version list: {e}"
    if not apply:
        extra = f" -> IDs {gv}" if gv else f" (! {problem})"
        print(f"    CurseForge: ~ would set file {file_id} to: {', '.join(names + [new])}{extra}")
        return True
    if not gv:
        print(f"    CurseForge: ! {problem}, nothing sent - add {new} by hand")
        return False
    body, ctype = multipart({"metadata": json.dumps({"fileID": file_id, "gameVersions": gv})})
    try:
        request(f"{CF_UPLOAD}/projects/{cf_id}/update-file", method="POST", data=body,
                headers={"X-Api-Token": tok, "Content-Type": ctype})
    except urllib.error.HTTPError as e:
        print(f"    CurseForge: ! HTTP {e.code}: {e.read().decode(errors='replace')[:300]}")
        return False
    print(f"    CurseForge: + {new} added to file {file_id}")
    return True


def main(argv):
    args, base, mods_only, apply = [], None, [], False
    it = iter(argv)
    for a in it:
        if a == "--base":
            base = next(it, "")
        elif a == "--mod":
            mods_only.append(next(it, ""))
        elif a == "--apply":
            apply = True
        else:
            args.append(a)
    if len(args) != 2:
        print(__doc__, file=sys.stderr)
        return 2
    mods_json, new = args
    if not base:
        parts = new.split(".")
        if len(parts) < 3:
            print(f"--base is needed for {new} (it has no last part to drop)", file=sys.stderr)
            return 2
        base = ".".join(parts[:-1])
    try:
        known = cgv.releases()
    except Exception as e:
        print(f"Minecraft version list not reachable: {e}", file=sys.stderr)
        return 1
    if new not in known:
        print(f"{new} is not a Minecraft release in Mojang's version list", file=sys.stderr)
        return 1
    mods = json.load(open(mods_json))
    unknown = [m for m in mods_only if m not in mods]
    if unknown:
        print(f"not in mods.yml: {', '.join(unknown)}", file=sys.stderr)
        return 2
    print(f"Add Minecraft {new} to the newest releases that list {base}"
          f"{'' if apply else ' (dry run, nothing is changed)'}\n")
    failed = 0
    for mod in mods_only or list(mods):
        cfg = mods[mod]
        if not cfg.get("modrinth") or not cfg.get("repo"):
            continue
        try:
            versions = request(f"{MODRINTH}/project/{cfg['modrinth']}/version")
        except Exception as e:
            print(f"== {mod}: ! Modrinth not readable ({e})")
            failed += 1
            continue
        picks = newest_per_loader(versions, base, new)
        if not picks:
            print(f"== {mod}: no release lists {base}")
            continue
        print(f"== {mod}")
        cfwidget, cf_error = None, ""
        if cfg.get("curseforge"):
            for attempt in (1, 2, 3):
                try:
                    cfwidget = request(f"{CFWIDGET}/{cfg['curseforge']}")
                    if isinstance(cfwidget, dict) and cfwidget.get("files"):
                        break
                    cf_error = f"no file list ({str(cfwidget)[:120]})"
                except urllib.error.HTTPError as e:
                    cf_error = f"HTTP {e.code} {e.reason}"
                except Exception as e:
                    cf_error = str(e)
                cfwidget = None
                time.sleep(10 * attempt)
        for v in picks:
            print(f"  {v['version_number']} ({', '.join(v.get('loaders') or [])}; now {', '.join(v.get('game_versions') or [])})")
            primary = next((f for f in v.get("files", []) if f.get("primary")), (v.get("files") or [None])[0])
            if not primary:
                print("    ! no file on Modrinth, skipped")
                continue
            try:
                ok, why = jar_allows(primary["url"], new)
            except Exception as e:
                ok, why = None, f"jar not readable ({e})"
            if ok is None:
                print(f"    ! {why}, skipped (check by hand)")
                continue
            if not ok:
                print(f"    - {why}: does not allow {new}, skipped (needs a release with a wider range)")
                continue
            print(f"    {why}: allows {new}")
            failed += not do_modrinth(v, new, apply)
            failed += not do_curseforge(cfg, v, new, apply, cfwidget, cf_error)
        print()
    if failed:
        print(f"{failed} change(s) failed")
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
