"""Checks community.json, the community plugin list: what the pull request that adds a plugin or
a version must pass before the maintainer merges it. Run by .github/workflows/community.yml; by
hand from the repository's folder:

    pip install dnfile==0.18.0
    python tools/check_community.py [--base old-community.json] [--root folder]
    python tools/check_community.py --scan HD2QD.<name>.dll ...   (only Requirement 5, on local files)

With --base (the list on main), versions already listed must keep their tag and SHA-256, and what
the pull request adds is summarised for the maintainer ($GITHUB_STEP_SUMMARY in Actions). Reads
GitHub's API, with $GITHUB_TOKEN when set. Exits 1 when a check fails.

It checks what can be checked without reading the source: the repository is public and its
licence is one of LICENCES, each listed version is a release of that repository whose file has
the listed SHA-256 and is a .NET assembly with a public type Plugin whose assembly version is the
listed version, the file was built by GitHub Actions from the commit of that version's tag (a
build provenance attestation, verified with `gh attestation verify`, so gh must be installed),
and the source of each version can be downloaded. It also looks inside the file for prebuilt
code (Requirement 5): a program or library embedded in it, plain or packed in gzip, zlib, deflate,
zip, xz, lzma or bzip2, an archive it cannot open (7z, RAR, an encrypted zip), and calls that load
an assembly at run time. It does not review the code: community plugins are listed as not
reviewed, and what it cannot see (encrypted data, a download at run time) is the maintainer's to
read in the source.
"""
import argparse
import bz2
import hashlib
import io
import json
import lzma
import os
import re
import shutil
import struct
import subprocess
import sys
import tempfile
import urllib.error
import urllib.request
import zipfile
import zlib

# The licences a community plugin may have (SPDX ids as GitHub reports them). Permissive ones, the
# weak copylefts and the GPL; never AGPL or a licence not named here. The mirror keeps each
# listed version's source beside its file, so a GPL plugin's
# source is offered wherever its file is.
LICENCES = {
    "MIT", "Apache-2.0", "BSD-2-Clause", "BSD-3-Clause", "ISC", "0BSD", "Unlicense",
    "MPL-2.0", "LGPL-2.1", "LGPL-3.0", "GPL-2.0", "GPL-3.0",
}
NAME = re.compile(r"^HD2QD\.[A-Za-z0-9_-]+\.dll$", re.I)
VERSION = re.compile(r"^\d+\.\d+\.\d+$")
API = 2
FILE_MAX = 25 * 1024 * 1024          # what one file of the Cloudflare mirror may be
TEXT_MAX = {"title": 60, "summary": 400}
REQUIRED = ("file", "title", "summary", "author", "repository", "license", "api", "versions")

# Each version is built by GitHub Actions, on a runner GitHub hosts, from the commit its tag names,
# and carries a build provenance attestation (actions/attest-build-provenance): then the file the
# list offers is the one the tag's source makes, not a file built elsewhere. The versions
# listed before the rule are named here; this set only gets shorter.
BEFORE_PROVENANCE = {("hd2qd.bilimusic.dll", "1.3.11")}

# No version carries a prebuilt program or library, or loads one at run time (Requirement 5): the
# manager loads a plugin into its own process, so security software takes what it does for the
# manager's doing. The versions listed before the rule are named here, and
# the versions whose pull request was last updated before the rule was published (HD2 Music 2.3.8,
# pull request 3: it embeds NuGet's QRCoder 1.4.3 unchanged). This set only
# gets shorter.
BEFORE_NO_PROGRAMS = {
    ("hd2qd.bilimusic.dll", "1.3.11"),
    ("hd2qd.lobbybrowser.dll", "1.10.2"),
    ("hd2qd.hd2music.dll", "2.3.8"),
}

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(HERE)


def get(url, binary=False, method="GET"):
    req = urllib.request.Request(url, method=method, headers={"User-Agent": "hd2qd-plugins-check"})
    if url.startswith("https://api.github.com/"):
        req.add_header("Accept", "application/vnd.github+json")
        if os.environ.get("GITHUB_TOKEN"):
            req.add_header("Authorization", "Bearer " + os.environ["GITHUB_TOKEN"])
    with urllib.request.urlopen(req, timeout=60) as r:
        data = r.read() if method == "GET" else b""
    if method != "GET":
        return None
    return data if binary else json.loads(data.decode("utf-8"))


def vkey(v):
    return tuple(int(x) for x in v.split("."))


def inspect(data):
    """The assembly's version (three numbers) and whether it has a public type named Plugin, as
    the manager looks for it; None when the file is not a .NET assembly."""
    import dnfile
    pe = dnfile.dnPE(data=data)
    try:
        if pe.net is None or pe.net.mdtables is None or not pe.net.mdtables.Assembly:
            return None
        a = pe.net.mdtables.Assembly.rows[0]
        version = "%d.%d.%d" % (a.MajorVersion, a.MinorVersion, a.BuildNumber)
        plugin = False
        for t in pe.net.mdtables.TypeDef.rows if pe.net.mdtables.TypeDef else []:
            # public and not nested (tdPublic), as the manager's IsPublic
            if str(t.TypeName) == "Plugin" and getattr(t.Flags, "tdPublic", False):
                plugin = True
        return version, plugin
    finally:
        pe.close()


# Requirement 5: everything a plugin runs is compiled from its repository's source by its release
# workflow. A program or library carried inside the DLL (or loaded at run time) is code no one
# can read, and it runs in the manager's own process, so an antivirus that flags it flags Quick
# Deploy (for example, HD2 Music 2.3.5 wrote out an embedded ffmpeg.exe).
UNPACK_MAX = 256 * 1024 * 1024       # what one packed stream may unpack to, here
DEPTH_MAX = 3                        # packed inside packed inside packed
CLOSED = ((b"7z\xbc\xaf\x27\x1c", "a 7z archive"), (b"Rar!\x1a\x07", "a RAR archive"))
# member -> what it does; matched on the referenced type's full name
LOADS = {
    ("System.Reflection.Assembly", "Load"): "byte[]",        # only the overloads that take bytes
    ("System.Reflection.Assembly", "LoadFrom"): None,
    ("System.Reflection.Assembly", "LoadFile"): None,
    ("System.Reflection.Assembly", "UnsafeLoadFrom"): None,
    ("System.AppDomain", "Load"): "byte[]",
    ("System.Runtime.Loader.AssemblyLoadContext", "LoadFromStream"): None,
    ("System.Runtime.Loader.AssemblyLoadContext", "LoadFromAssemblyPath"): None,
}
STARTS = {("System.Diagnostics.Process", "Start"), ("System.Diagnostics.ProcessStartInfo", ".ctor")}


def is_pe(data, at):
    """A Windows program or library (an MZ header whose e_lfanew points at "PE\\0\\0") at data[at:]."""
    if data[at:at + 2] != b"MZ" or len(data) < at + 0x40:
        return False
    lfanew = struct.unpack_from("<I", data, at + 0x3C)[0]
    return 0x40 <= lfanew < 0x1000 and data[at + lfanew:at + lfanew + 4] == b"PE\0\0"


def _unpack(kind, data):
    """What a packed stream holds (at most UNPACK_MAX), or None when it is not one."""
    try:
        if kind == "zip":
            out = []
            with zipfile.ZipFile(io.BytesIO(data)) as z:
                for i in z.infolist():
                    if i.flag_bits & 1:
                        return "encrypted"
                    with z.open(i) as f:
                        out.append(f.read(UNPACK_MAX))
            return out
        if kind in ("gzip", "zlib", "deflate"):
            d = zlib.decompressobj({"gzip": 16 + zlib.MAX_WBITS, "zlib": zlib.MAX_WBITS, "deflate": -zlib.MAX_WBITS}[kind])
        elif kind in ("xz", "lzma"):
            d = lzma.LZMADecompressor(lzma.FORMAT_XZ if kind == "xz" else lzma.FORMAT_ALONE)
        elif kind == "bzip2":
            d = bz2.BZ2Decompressor()
        out = d.decompress(data, UNPACK_MAX)
        return [out] if len(out) >= 0x40 else None
    except (zlib.error, lzma.LZMAError, OSError, EOFError, ValueError, zipfile.BadZipFile, NotImplementedError):
        return None


def _magic(data):
    """(offset, kind) of each stream whose signature appears anywhere in data."""
    for sig, kind in ((b"\x1f\x8b\x08", "gzip"), (b"PK\x03\x04", "zip"), (b"\xfd7zXZ\x00", "xz"),
                      (b"BZh", "bzip2")):
        at = data.find(sig)
        while at >= 0:
            if kind != "bzip2" or data[at + 4:at + 10] == b"\x31\x41\x59\x26\x53\x59":
                yield at, kind
            at = data.find(sig, at + 1)


def find_code(data, starts, depth=0, path="the file", place=None):
    """Where prebuilt code is in data: a program or library, plain or packed, or an archive that
    cannot be opened. starts are offsets where a stream without a signature (zlib, raw deflate,
    lzma) may begin: the resources' and initialised fields' first bytes. place names an offset of
    the file itself (its resource, for the author to find)."""
    found = []
    where = place or (lambda at: "%s at offset %d" % (path, at))
    at = data.find(b"MZ", 1 if depth == 0 else 0)      # the file itself starts with one
    while at >= 0:
        if is_pe(data, at):
            found.append("%s is or holds a program or library" % where(at) if place else
                         "%s holds a program or library at offset %d" % (path, at))
            if len(found) >= 5:
                break
        at = data.find(b"MZ", at + 1)
    for sig, what in CLOSED:
        at = data.find(sig)
        if at >= 0:
            found.append("%s holds %s, which this check cannot open" % (where(at), what))
    if depth >= DEPTH_MAX:
        return found
    tries = list(_magic(data))
    for s in starts:
        if data[s:s + 1] == b"\x78" and (data[s] * 256 + data[s + 1]) % 31 == 0:
            tries.append((s, "zlib"))
        tries += [(s, "lzma"), (s, "deflate")]
    for at, kind in tries:
        got = _unpack(kind, data[at:])
        if got == "encrypted":
            found.append("%s holds an encrypted zip, which this check cannot open" % where(at))
        elif got:
            for i, part in enumerate(got):
                found += find_code(part, [0], depth + 1, "%s, unpacked as %s%s," % (where(at), kind, " (member %d)" % i if kind == "zip" else ""))
    return found


def _type_name(ref):
    """Namespace.Name of the TypeRef or TypeDef a MemberRef's parent points at, else ""."""
    row = getattr(ref, "row", None)
    if row is None or not hasattr(row, "TypeName"):
        return ""
    ns = str(getattr(row, "TypeNamespace", "") or "")
    return (ns + "." if ns else "") + str(row.TypeName)


def _takes_bytes(sig):
    """Whether a method signature's parameters include byte[] (SZARRAY U1)."""
    b = bytes(sig)
    i = 1                                   # calling convention
    if b and b[0] & 0x10:                   # generic: count of type parameters
        i += 1
    i += 1 if i < len(b) and b[i] < 0x80 else 2   # parameter count (compressed)
    return b"\x1d\x05" in b[i:]


def scan(data):
    """(failures, notes) about the code a plugin carries or loads, Requirement 5."""
    import dnfile
    pe = dnfile.dnPE(data=data)
    try:
        starts, spans = [], []
        t = pe.net.mdtables
        try:
            # each embedded resource is a 4-byte length, then its bytes, from the CLR header's Resources
            base = pe.get_offset_from_rva(pe.net.struct.ResourcesRva)
            for row in (t.ManifestResource.rows if t.ManifestResource else []):
                if row.Implementation is None or getattr(row.Implementation, "row", None) is None:
                    at = base + row.Offset + 4
                    size = struct.unpack_from("<I", data, at - 4)[0]
                    starts.append(at)
                    spans.append((at, at + size, str(row.Name)))
        except Exception:
            pass

        def place(at):
            for a, b, name in spans:
                if a <= at < b:
                    return "the resource %s" % name if at == a else "the resource %s, at offset %d in it," % (name, at - a)
            return "the file, at offset %d," % at
        for row in (t.FieldRva.rows if t.FieldRva else []):
            try:
                starts.append(pe.get_offset_from_rva(row.Rva))
            except Exception:
                pass
        fails = find_code(data, sorted(set(starts)), place=place)
        notes, loads, runs = [], set(), False
        for m in (t.MemberRef.rows if t.MemberRef else []):
            key = (_type_name(m.Class), str(m.Name))
            if key in LOADS and (LOADS[key] is None or _takes_bytes(m.Signature.value)):
                loads.add("%s.%s" % key)
            if key in STARTS:
                runs = True
        if loads:
            fails.append("it loads assemblies at run time (%s)" % ", ".join(sorted(loads)))
        if runs:
            notes.append("it starts programs (Process.Start): read which, in the source")
        native = sorted({str(m.ImportScope.row.Name) for m in (t.ImplMap.rows if t.ImplMap else [])
                         if getattr(m.ImportScope, "row", None) is not None})
        if native:
            notes.append("it calls native code in %s: read what, in the source" % ", ".join(native))
        return fails, notes
    finally:
        pe.close()


class Check:
    def __init__(self):
        self.errors, self.notes, self.rows = [], [], []

    def fail(self, where, what):
        self.errors.append("%s: %s" % (where, what))

    def note(self, where, what):
        self.notes.append("%s: %s" % (where, what))


def check_entry(c, p, base_entry):
    f = p.get("file") or "(no file)"
    for k in REQUIRED:
        if k not in p:
            c.fail(f, "missing \"%s\"" % k)
    if c.errors and any(e.startswith(f + ": missing") for e in c.errors):
        return
    if not NAME.match(p["file"]):
        c.fail(f, "the file must be named HD2QD.<name>.dll")
    for k, n in TEXT_MAX.items():
        if not isinstance(p[k], str) or not p[k].strip():
            c.fail(f, "\"%s\" is empty" % k)
        elif len(p[k]) > n:
            c.fail(f, "\"%s\" is %d characters, at most %d" % (k, len(p[k]), n))
    if p["api"] != API:
        c.fail(f, "\"api\" must be %d" % API)
    if p["license"] not in LICENCES:
        c.fail(f, "licence %s is not accepted; accepted: %s" % (p["license"], ", ".join(sorted(LICENCES))))
    if not re.match(r"^[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+$", p["repository"]):
        c.fail(f, "\"repository\" must be owner/name of a GitHub repository")
        return
    if base_entry and base_entry.get("repository") != p["repository"]:
        c.note(f, "the repository changed from %s to %s" % (base_entry.get("repository"), p["repository"]))

    try:
        repo = get("https://api.github.com/repos/" + p["repository"])
    except urllib.error.HTTPError as e:
        c.fail(f, "repository %s cannot be read (%d): it must be public" % (p["repository"], e.code))
        return
    if repo.get("private"):
        c.fail(f, "repository %s is private" % p["repository"])
    spdx = (repo.get("license") or {}).get("spdx_id")
    if spdx != p["license"]:
        c.fail(f, "GitHub reads the repository's licence as %s, the list says %s (a LICENSE file GitHub recognises is needed)"
               % (spdx or "none", p["license"]))

    versions = p["versions"]
    if not isinstance(versions, list) or not versions:
        c.fail(f, "\"versions\" lists no version")
        return
    seen = set()
    old = {v.get("version"): v for v in (base_entry or {}).get("versions", [])}
    for v in versions:
        w = "%s %s" % (f, v.get("version"))
        if not all(isinstance(v.get(k), str) for k in ("version", "tag", "sha256")):
            c.fail(w, "each version is {version, tag, sha256}")
            continue
        if not VERSION.match(v["version"]):
            c.fail(w, "the version must be three numbers, as the assembly's")
            continue
        if v["version"] in seen:
            c.fail(w, "listed twice")
        seen.add(v["version"])
        if v["version"] in old:
            o = old[v["version"]]
            if o.get("tag") != v["tag"] or o.get("sha256", "").lower() != v["sha256"].lower():
                c.fail(w, "a version already listed cannot change its tag or file; release a new version")
            continue                        # checked when it was added
        check_version(c, p, v, w)

    if base_entry is None:
        c.rows.append((p, None, max(versions, key=lambda v: vkey(v["version"]) if VERSION.match(v.get("version", "")) else (0,))))
    else:
        new = [v for v in versions if v.get("version") not in old]
        if new:
            prev = max(old.values(), key=lambda v: vkey(v["version"])) if old else None
            c.rows.append((p, prev, max(new, key=lambda v: vkey(v["version"]) if VERSION.match(v.get("version", "")) else (0,))))


def check_version(c, p, v, w):
    asset = p.get("asset") or p["file"]
    try:
        rel = get("https://api.github.com/repos/%s/releases/tags/%s" % (p["repository"], urllib.request.quote(v["tag"], safe="")))
    except urllib.error.HTTPError as e:
        c.fail(w, "no release with tag %s (%d)" % (v["tag"], e.code))
        return
    if rel.get("draft") or rel.get("prerelease"):
        c.fail(w, "release %s is a draft or a pre-release" % v["tag"])
    a = next((x for x in rel.get("assets") or [] if x["name"] == asset), None)
    if a is None:
        c.fail(w, "release %s has no file %s" % (v["tag"], asset))
        return
    if a["size"] > FILE_MAX:
        c.fail(w, "%s is %.1f MB, at most %d MB" % (asset, a["size"] / 1048576, FILE_MAX // 1048576))
        return
    data = get(a["browser_download_url"], binary=True)
    sha = hashlib.sha256(data).hexdigest()
    if sha != v["sha256"].lower():
        c.fail(w, "the release's %s has SHA-256 %s, the list says %s" % (asset, sha, v["sha256"]))
        return
    got = inspect(data)
    if got is None:
        c.fail(w, "%s is not a .NET assembly" % asset)
        return
    version, plugin = got
    if not plugin:
        c.fail(w, "%s has no public type named Plugin" % asset)
    if version != v["version"]:
        c.fail(w, "the assembly's version is %s, the list says %s" % (version, v["version"]))
    fails, notes = scan(data)
    if (p["file"].lower(), v["version"]) in BEFORE_NO_PROGRAMS:
        fails = []
    for x in fails:
        c.fail(w, "%s: %s (README, Requirements 5)" % (asset, x))
    for x in notes:
        c.note(w, x)
    if (p["file"].lower(), v["version"]) not in BEFORE_PROVENANCE:
        why = provenance(p["repository"], v["tag"], data)
        if why:
            c.fail(w, "%s was not shown to be built by GitHub Actions from the commit of tag %s: %s (README, Requirements 2)"
                   % (asset, v["tag"], why))
    # the source of this version: what the mirror keeps beside the file
    try:
        get("https://api.github.com/repos/%s/zipball/%s" % (p["repository"], urllib.request.quote(v["tag"], safe="")), method="HEAD")
    except urllib.error.HTTPError as e:
        c.fail(w, "the source at tag %s cannot be downloaded (%d)" % (v["tag"], e.code))


def provenance(repo, tag, data):
    """None when the file carries a build provenance attestation that GitHub signed for a workflow
    run of repo, on a runner GitHub hosts, at the commit tag names; otherwise why not."""
    try:
        commit = get("https://api.github.com/repos/%s/commits/%s" % (repo, urllib.request.quote(tag, safe="")))["sha"]
    except urllib.error.HTTPError as e:
        return "the commit of tag %s cannot be read (%d)" % (tag, e.code)
    exe = shutil.which("gh")
    if not exe:
        return "gh (GitHub CLI) is needed to verify the attestation and is not installed here"
    env = dict(os.environ)
    if env.get("GITHUB_TOKEN") and not env.get("GH_TOKEN"):
        env["GH_TOKEN"] = env["GITHUB_TOKEN"]
    with tempfile.TemporaryDirectory() as d:
        path = os.path.join(d, "file.dll")
        with open(path, "wb") as f:
            f.write(data)
        try:
            # the commit, not the ref: a release workflow may run on a branch at the tag's commit
            r = subprocess.run([exe, "attestation", "verify", path, "--repo", repo,
                                "--source-digest", commit, "--deny-self-hosted-runners"],
                               capture_output=True, text=True, encoding="utf-8", errors="replace", env=env, timeout=300)
        except subprocess.TimeoutExpired:
            return "gh attestation verify did not answer in 5 minutes"
    if r.returncode == 0:
        return None
    text = r.stderr + "\n" + r.stdout
    if "HTTP 404" in text or "no attestations found" in text:
        return "the file has no build provenance attestation in %s (actions/attest-build-provenance)" % repo
    lines = [x.strip() for x in text.splitlines() if x.strip()]
    return " / ".join(lines[-3:]) or "gh attestation verify failed (%d)" % r.returncode


def check_locales(c, files):
    d = os.path.join(ROOT, "locales")
    for n in sorted(os.listdir(d)):
        if not n.endswith(".json"):
            continue
        try:
            loc = json.load(open(os.path.join(d, n), encoding="utf-8"))
        except ValueError as e:
            c.fail("locales/" + n, "not JSON: %s" % e)
            continue
        for f, t in loc.items():
            if f.lower() not in files:
                c.fail("locales/" + n, "%s is in neither list" % f)
            elif not isinstance(t, dict) or set(t) - {"title", "summary"}:
                c.fail("locales/%s %s" % (n, f), "only \"title\" and \"summary\" are translated")
            else:
                for k, m in TEXT_MAX.items():
                    if len(t.get(k) or "") > m:
                        c.fail("locales/%s %s" % (n, f), "\"%s\" is over %d characters" % (k, m))


def summary(c):
    lines = ["## Community list", ""]
    if c.errors:
        lines += ["**%d check(s) failed.**" % len(c.errors), ""] + ["- " + e for e in c.errors] + [""]
    else:
        lines += ["Every check passed. Nothing here reviews the code: read the changes below before merging.", ""]
    if c.notes:
        lines += ["Look at:", ""] + ["- " + n for n in c.notes] + [""]
    if c.rows:
        lines += ["| Plugin | Version | Licence | Source | Changes |", "|---|---|---|---|---|"]
        for p, prev, v in c.rows:
            r = p["repository"]
            src = "[%s](https://github.com/%s/tree/%s)" % (v["tag"], r, v["tag"])
            ch = ("[%s...%s](https://github.com/%s/compare/%s...%s)" % (prev["tag"], v["tag"], r, prev["tag"], v["tag"])
                  if prev else "new plugin")
            lines.append("| %s `%s` | %s | %s | %s | %s |" % (p["title"], p["file"], v["version"], p["license"], src, ch))
    return "\n".join(lines) + "\n"


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--base", help="community.json as it is on main")
    ap.add_argument("--root", help="the repository's folder (default: this script's parent)")
    ap.add_argument("--scan", nargs="+", metavar="DLL", help="only look inside these files for prebuilt code (Requirement 5)")
    a = ap.parse_args()
    if a.scan:
        bad = 0
        for f in a.scan:
            fails, notes = scan(open(f, "rb").read())
            print("%s: %s" % (os.path.basename(f), "FAIL" if fails else "ok"))
            for x in fails:
                print("  fail: " + x)
            for x in notes:
                print("  look: " + x)
            bad += bool(fails)
        return 1 if bad else 0
    global ROOT
    ROOT = a.root or ROOT
    c = Check()
    try:
        listed = json.load(open(os.path.join(ROOT, "community.json"), encoding="utf-8"))
    except ValueError as e:
        print("community.json is not JSON: %s" % e)
        return 1
    base = {}
    if a.base and os.path.exists(a.base) and os.path.getsize(a.base) > 0:
        base = {p.get("file", "").lower(): p for p in json.load(open(a.base, encoding="utf-8")).get("plugins", [])}
    official = {p["file"].lower() for p in json.load(open(os.path.join(ROOT, "plugins.json"), encoding="utf-8"))["plugins"]}
    if listed.get("format") != 1 or not isinstance(listed.get("plugins"), list):
        c.fail("community.json", "must be {\"format\": 1, \"plugins\": [...]}")
    else:
        files = set()
        for p in listed["plugins"]:
            f = (p.get("file") or "").lower()
            if f in official:
                c.fail(p.get("file"), "an official plugin has this file name")
            if f in files:
                c.fail(p.get("file"), "listed twice")
            files.add(f)
            check_entry(c, p, base.get(f))
        for f in set(base) - files:
            c.note(base[f].get("file"), "removed from the list")
        check_locales(c, files | official)
    text = summary(c)
    print(text)
    if os.environ.get("GITHUB_STEP_SUMMARY"):
        with open(os.environ["GITHUB_STEP_SUMMARY"], "a", encoding="utf-8") as s:
            s.write(text)
    return 1 if c.errors else 0


if __name__ == "__main__":
    sys.exit(main())
