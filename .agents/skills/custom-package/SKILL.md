---
name: custom-package
description: Add a NosArch custom package (PKGBUILD under ./packages). Use when asked to package an app or to turn an
    AppImage, GitHub release, vendor tarball, or curl-pipe-bash installer into a package Decman can manage.
---

# Add custom package

Add a custom package to NosArch. A PKGBUILD in `./packages` that turns an AppImage, vendor tarball, or `curl | bash`
payload into an Arch package Decman can manage.

The source of truth for every step is `PACKAGES.md`. Read it when a step needs more than the summary below.

## Inputs

You need:

- The app's name (for example, "OpenChamber").
- Where the payload comes from: a GitHub release URL, a direct download URL, or an installer command.

If the name or the payload source is missing from the user's message, ask for it.

## Workflow

Before creating the package, verify that the package doesn't already exist in Arch's official package repos.

1. **Create the directory**: one directory per package under `nosarch/packages/`, named exactly as the `pkgname` it
   builds, suffixed with `-nosarch` to avoid AUR name collisions.
2. **Resolve and pin the payload**: find the actual file `package()` fetches and pin its `sha256sum`. For a
   `curl https://... | bash` installer, read the script with `less` to find the real URL(s) it fetches. Do not run
   the installer.
3. **Write the PKGBUILD**: Use the `writing-pkgbuilds` skill for writing the PKGBUILD in NosArch's style.
4. **Declare upstream.** Add the package's `upstream.json` so the version checker works:
   `{ "kind": "github", "repo": "<owner>/<repo>" }` when the app has GitHub releases, otherwise `json`, then
   `text`, and `regex` only as a last resort (fragile).
5. **Validate**: run `python3 custom_pkg_tool.py validate --package <pkgname>`. Offer `--build` too so namcap
   audits `depends` (slower). Also check what the package would install: `pacman --query --list --file *.pkg.tar.zst`.
6. **Check it in CI's environment and time it**: run `python3 bench_ci.py --outdated <pkgname>`. It builds the package
   in the container the update workflow uses, where only the listed build tools exist. Report a build or namcap
   failure, or a total over the time budget, instead of leaving it for the scheduled run to find.

## Response style

Follow this output contract:

- One sentence stating the package name and from what source.
- Then exactly these sections, in this order:
    - **Checks ran**: bulleted list of each command executed and its result.
    - **Follow-ups**: only what the user must still do (for example a root dry-run of decman).
      Omit the section when there is nothing to follow up on.
- Do not narrate the PKGBUILD line by line or restate the workflow steps back to the user.
