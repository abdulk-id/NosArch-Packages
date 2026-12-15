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
