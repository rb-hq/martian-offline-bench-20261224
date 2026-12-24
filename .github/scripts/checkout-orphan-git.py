#!/usr/bin/env python3
"""Narrow checkout auth traversal for a known public fixture with an orphan gitlink."""
import os
from pathlib import Path
import subprocess
import sys

REAL_GIT = "/usr/bin/git"
EXPECTED_HEAD = "6ad6fe3899f630ccf922ce7ac681147dc7987435"
BENCHMARK_REPOSITORY = "rb-hq/martian-offline-bench-20261224"
COMMANDS = {
    r"""sh -c "git config --local --name-only --get-regexp 'core\.sshCommand' && git config --local --unset-all 'core.sshCommand' || :""" + '"': "core.sshCommand",
    r"""sh -c "git config --local --name-only --get-regexp 'http\.https\:\/\/github\.com\/\.extraheader' && git config --local --unset-all 'http.https://github.com/.extraheader' || :""" + '"': "http.https://github.com/.extraheader",
    "git config --local --show-origin --name-only --get-regexp remote.origin.url": None,
}


def git(cwd, *args, check=True):
    return subprocess.run([REAL_GIT, "-C", str(cwd), *args], check=check, capture_output=True)


def gitlinks(root):
    for row in git(root, "ls-files", "--stage", "-z").stdout.split(b"\0"):
        if not row:
            continue
        metadata, path = row.split(b"\t", 1)
        if metadata.split()[0] == b"160000":
            yield Path(os.fsdecode(path))


def actual_modules(root):
    root_gitdir = Path(os.fsdecode(git(root, "rev-parse", "--absolute-git-dir").stdout.rstrip(b"\n"))).resolve()
    gitdirs = {root_gitdir}
    modules = []

    def walk(worktree):
        for name in gitlinks(worktree):
            if name.is_absolute() or ".." in name.parts:
                raise ValueError("unexpected gitlink path")
            path = worktree / name
            if path.resolve() != path:
                raise ValueError("unexpected symlink in gitlink path")
            marker = path / ".git"
            if not marker.exists() and not marker.is_symlink():
                if path.exists() and (not path.is_dir() or any(path.iterdir())):
                    raise ValueError("unexpected nonempty uninitialized gitlink")
                continue
            if marker.is_symlink() or Path(os.fsdecode(git(path, "rev-parse", "--show-toplevel").stdout.rstrip(b"\n"))).resolve() != path:
                raise ValueError("invalid initialized submodule worktree")
            gitdir = Path(os.fsdecode(git(path, "rev-parse", "--absolute-git-dir").stdout.rstrip(b"\n"))).resolve()
            if not gitdir.is_relative_to(root_gitdir) and not gitdir.is_relative_to(path):
                raise ValueError("submodule gitdir escapes the fixture")
            if gitdir in gitdirs:
                raise ValueError("duplicate submodule gitdir")
            gitdirs.add(gitdir)
            modules.append(path)
            walk(path)

    walk(root)
    # Do not ignore preexisting orphan gitdirs or symlinks containing auth.
    for gitdir in gitdirs:
        storage = gitdir / "modules"
        if storage.is_symlink():
            raise ValueError("unexpected symlink in submodule storage")
        if storage.exists():
            for entry in storage.rglob("*"):
                if entry.is_symlink() or (entry.name == "config" and entry.parent.resolve() not in gitdirs):
                    raise ValueError("unmapped submodule credentials storage")
    return modules


def main():
    args = sys.argv[1:]
    if len(args) != 4 or args[:3] != ["submodule", "foreach", "--recursive"] or args[3] not in COMMANDS:
        os.execv(REAL_GIT, [REAL_GIT, *args])
    workspace = os.environ.get("GITHUB_WORKSPACE")
    if not workspace or os.environ.get("GITHUB_REPOSITORY") != BENCHMARK_REPOSITORY:
        os.execv(REAL_GIT, [REAL_GIT, *args])
    root = Path(workspace).resolve()
    if Path.cwd().resolve() != root:
        os.execv(REAL_GIT, [REAL_GIT, *args])
    head = git(root, "rev-parse", "--verify", "HEAD", check=False)
    if head.returncode or head.stdout.decode().strip() != EXPECTED_HEAD:
        os.execv(REAL_GIT, [REAL_GIT, *args])
    if any(name in os.environ for name in ("GIT_DIR", "GIT_WORK_TREE", "GIT_INDEX_FILE", "GIT_COMMON_DIR", "GIT_CONFIG", "GIT_PREFIX")):
        raise ValueError("unexpected Git path override")
    if (
        Path(os.fsdecode(git(root, "rev-parse", "--show-toplevel").stdout.rstrip(b"\n"))).resolve() != root
        or git(root, "diff", "--cached", "--quiet", "HEAD", check=False).returncode
        or Path("sentry-repo") not in set(gitlinks(root))
    ):
        raise ValueError("fixture index does not match its known commit")
    key = COMMANDS[args[3]]
    for path in actual_modules(root):
        if key is None:
            # checkout opens these config paths again from the parent, so report absolute origins.
            result = git(path, "config", "--local", "--name-only", "--get-regexp", r"^remote\.origin\.url$")
            gitdir = Path(os.fsdecode(git(path, "rev-parse", "--absolute-git-dir").stdout.rstrip(b"\n"))).resolve()
            config = Path(os.fsdecode(git(path, "rev-parse", "--path-format=absolute", "--git-path", "config").stdout.rstrip(b"\n")))
            if config.is_symlink() or config.resolve().parent != gitdir or not config.is_file() or not result.stdout:
                raise ValueError("submodule origin config cannot be verified")
            sys.stdout.buffer.write(b"file:" + os.fsencode(config.resolve()) + b"\tremote.origin.url\n")
        else:
            # Same auth keys as checkout, never print their values. Fail closed on a Git error.
            result = git(path, "config", "--local", "--unset-all", key, check=False)
            if result.returncode not in (0, 5):
                result.check_returncode()


if __name__ == "__main__":
    try:
        main()
    except (OSError, ValueError, subprocess.CalledProcessError):
        print("fixture submodule auth cleanup could not be verified", file=sys.stderr)
        sys.exit(1)
