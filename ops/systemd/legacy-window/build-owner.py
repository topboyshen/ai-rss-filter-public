"""Build in a NEW private staging directory. Never install or start a service."""
import argparse
import hashlib
from importlib import metadata
import os
from pathlib import Path
import shutil
import stat
import subprocess
import sys

BASE = Path("/opt/ai-rss-filter")
WINDOW = Path("/opt/ai-rss-legacy-runtime")
CODE = Path(__file__).resolve().parents[3]


def manifest(root, *, window=False):
    digest = hashlib.sha256()

    def visit(path):
        info = path.lstat()
        if not (stat.S_ISDIR(info.st_mode) or stat.S_ISREG(info.st_mode) and info.st_nlink == 1):
            raise ValueError("unsafe path in staged tree")
        if window and (info.st_uid != os.getuid() or info.st_mode & 0o022
                       or path.name.endswith((".pth", "sitecustomize.py", "usercustomize.py"))):
            raise ValueError("unsafe window runtime")
        digest.update(os.fsencode((WINDOW if window else BASE) / path.relative_to(root)) + b"\0")
        if path.is_dir():
            for child in sorted(path.iterdir(), key=lambda item: os.fsencode(item.name)):
                visit(child)
        else:
            with path.open("rb") as stream:
                digest.update(hashlib.file_digest(stream, "sha256").digest())

    for part in ((".",) if window else ("owner/deps", "owner/runtime", "source")):
        visit(root / part)
    return digest.hexdigest()


def copy_tree(src, dst):
    def exclude(directory, names):
        return [n for n in names if n in ("__pycache__", "site-packages", "dist-packages", "sitecustomize.py")
                or n.startswith("config-3.11-") or n.endswith((".pyc", ".pyo", ".a"))
                or (Path(directory) / n).is_symlink()]
    shutil.copytree(src, dst, ignore=exclude, copy_function=shutil.copyfile)


def copy_dependencies(site, target):
    for name in ("psycopg", "psycopg_binary", "psycopg_binary.libs", "packaging"):
        copy_tree(site / name, target / name)
    shutil.copyfile(site / "typing_extensions.py", target / "typing_extensions.py")


def window_runtime(root, prefix, site):
    """Stage a standalone CLI runtime without changing the enrolled owner tree."""
    exe = root / "bin/python3.11"
    exe.parent.mkdir()
    shutil.copyfile(prefix / "bin/python3.11", exe)
    exe.chmod(0o500)
    copy_tree(prefix / "lib/python3.11", root / "lib/python3.11")
    # Isolated CPython reads only these relative paths. Never import site.
    exe.with_name("python3.11._pth").write_text("../lib/python3.11\n../lib/python3.11/lib-dynload\n../deps\n")
    deps = root / "deps"
    copy_dependencies(site, deps)
    pins = dict(line.split("==") for group in ("prod", "ops")
                for line in (CODE / f"requirements-{group}.txt").read_text().splitlines() if "==" in line)
    for name in ("psycopg", "psycopg-binary", "packaging", "typing_extensions"):
        info = site / f"{name.replace('-', '_')}-{pins[name]}.dist-info"
        dist = metadata.Distribution.at(info)
        if dist.version != pins[name] or dist.name.lower().replace("-", "_") != name.replace("-", "_"):
            raise ValueError("unexpected runtime distribution")
        target = deps / info.name
        target.mkdir()
        shutil.copyfile(info / "METADATA", target / "METADATA")
    return manifest(root, window=True)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("stage", type=Path)
    parser.add_argument("python_prefix", type=Path)
    parser.add_argument("site_packages", type=Path)
    parser.add_argument("--window-runtime", action="store_true", help="stage only the separate window and capture runtime")
    args = parser.parse_args()
    if sys.version_info[:2] != (3, 11) or not sys.flags.isolated or not sys.dont_write_bytecode:
        parser.error("use isolated CPython 3.11 -IB")
    os.umask(0o077)
    root = args.stage.absolute()
    root.mkdir(mode=0o700)
    owner = root / "owner"
    prefix = args.python_prefix.resolve()
    if args.window_runtime:
        print(window_runtime(root, prefix, args.site_packages))
        return
    lib = prefix / "lib/python3.11"
    copy_tree(lib, owner / "runtime/lib/python3.11")
    copy_dependencies(args.site_packages, owner / "deps")
    for package in ("scripts", "db", "services", "utils", "core"):
        target = root / "source" / package
        target.mkdir(parents=True)
        for src in (CODE / package).glob("*.py"):
            if src.is_symlink():
                raise ValueError("unexpected link in project source")
            shutil.copyfile(src, target / src.name)
    for name in ("scoring_provenance.py", "scoring_explanation.py"):
        shutil.copyfile(CODE / name, root / "source" / name)
    digest = manifest(root)
    exe = owner / "legacy-freeze-owner"
    subprocess.run(["/usr/bin/gcc", "-Wall", "-Wextra", "-Werror", "-O2", "-fstack-protector-strong",
                    "-D_FORTIFY_SOURCE=2", "-fPIE", "-pie", "-Wl,-z,relro,-z,now", "-Wl,--export-dynamic",
                    "-I" + str(prefix / "include/python3.11"), "-I" + str(prefix / "include"),
                    '-DOWNER_MANIFEST="' + digest + '"', str(Path(__file__).with_name("owner.c")),
                    str(lib / "config-3.11-x86_64-linux-gnu/libpython3.11-pic.a"),
                    "-lz", "-lexpat", "-lm", "-ldl", "-lpthread", "-lcrypto", "-o", str(exe)], check=True)
    exe.chmod(0o500)
    print(digest, hashlib.sha256(exe.read_bytes()).hexdigest())


if __name__ == "__main__":
    main()
