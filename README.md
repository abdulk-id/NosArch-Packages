# NosArch Packages

PKGBUILDs for [NosArch](https://github.com/abdulk-id/NosArch)'s custom packages.

Custom packages let NosArch install an app as a pacman package. This covers apps with no Arch package, such as
AppImages, `curl https://... | bash` installers, and vendor tarballs. They also let NosArch avoid the AUR.

[PACKAGES.md](PACKAGES.md) documents how to add a package, how versions are tracked, and the traps worth knowing
before writing a PKGBUILD.

## Custom package tool

> NOTE: Do not run the tool as root.

`custom_pkg_tool.py` validates, checks, and updates the PKGBUILDs:

```sh
python3 custom_pkg_tool.py validate      # parse and namcap audit
python3 custom_pkg_tool.py refresh       # check which packages are behind upstream
python3 custom_pkg_tool.py update        # update packages
```

The same commands are available as [mise](https://mise.jdx.dev) tasks:

```sh
mise chk    # validate
mise ref    # refresh
mise upd    # update
```

Flags:

- `-p/--package` to manage a specific package.
- `-q/--quiet` to print only what needs attention.
- `validate` takes `-b/--build` to build each package so namcap can audit `depends` (slow).
- `update` takes `-n/--dry-run` to preview.

Exit codes are:

- `1` for errors that would fail a build (outranks warnings).
- `2` for warnings that would still build.

Dependencies: `base-devel` and `pacman-contrib`.

## Workflow timing

On a normal day the update workflow's job should finish within a minute, not counting time queued on GitHub. `bench_ci.py` runs its setup and update steps in a local
container and estimates the time on GitHub. It needs docker and a logged-in `gh`, and fails when over budget or when
a package does not build in the CI environment.

```sh
mise bench                                  # worst case: every package has a new release
mise bench -- --outdated zeron-nosarch      # one package, e.g. after adding or changing it
mise bench -- --outdated none               # the packages as they are now
```

Downloads are cached in `~/.cache/nosarch-bench` (about 5 GB after a worst-case run; safe to delete).
