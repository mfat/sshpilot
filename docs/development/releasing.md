# Releasing

"Release the next version" means: everything below, without asking how the
notes should look.

## Version

The last tag plus one patch step (6.5.6 → 6.5.7). Take a minor step only when
the user asks for it.

## Release notes

They are read by users in the app store, on the GitHub release page and in
package changelogs. Write them for someone who uses the app and knows nothing
about its code. Layout:

```text
SSH Pilot 6.5.7 fixes saved passwords being offered to the wrong server and makes login profiles more reliable.

New Features:

- Links to folders now open like folders in the file manager.

Fixes:

- Fixed a saved password being lost when you changed a connection's port.
```

- One introduction sentence with the two or three things that matter most.
- Then `New Features:` and `Fixes:`. Leave out a section with nothing in it.
- `- ` before every note: one short, simple sentence.
- No category in front of a note (`File manager: …`), and none repeated from
  line to line. Name the part of the app within the sentence, only where it
  is not clear without it. Keep notes about the same thing together.
- Keep the list short: join related changes and leave out minor ones.
- Say what the user sees: what went wrong or what they can do now. No class,
  file, commit or protocol names, no issue or scanner numbers.
- Most important first.
- Say so when a change asks something of the user ("you may be asked for the
  password once more").
- Leave out what no user of the last release could notice: tests, CI,
  refactoring, and bugs that were introduced *and* fixed since that release.
  Check this with `git log`; subjects alone do not tell.
- Sum up small hardening and stability work in one last line.
- No links and no `--` line: they fail AppStream validation and with it the
  .deb and .rpm builds. The release page gets its own links automatically.
- Do not translate them.

## Steps

1. `git log <last tag>..HEAD`, reading the bodies of the commits that matter,
   and write the notes to a file.
2. `main` is pushed and its required CI is green (Tests, Test environment, GUI
   contracts, GUI tests, Windows). The latest push run of each workflow
   must have succeeded on that exact branch and commit. A workflow that
   ignores everything a commit changed (docs, say) starts no run for it and
   counts with its run on the commit before. The source Flatpak
   result is informational because the release builds and tests its own Flatpak.
3. Dry run in a throwaway worktree:

   ```bash
   git worktree add /tmp/release-check HEAD && cd /tmp/release-check
   scripts/bump-version.sh 6.5.7 < notes.txt
   msgfmt --xml -d po --template data/io.github.mfat.sshpilot.metainfo.xml.in -o m.xml
   appstreamcli validate --no-net m.xml
   ```

4. Start it, with `scripts/release.sh` or directly:

   ```bash
   gh workflow run release.yml --ref main -f version=6.5.7 \
     -f "changelog=$(cat notes.txt)" -f prerelease=false -f branch=main
   ```

   Nothing is public before every package is built:

   - **prepare** bumps the version on a branch of its own, `release/v6.5.7`,
     after comparing the bump with the tested source;
   - **build** runs the .deb, .rpm, AppImage, Windows, macOS and Flatpak
     workflows on that branch (`scripts/release_packages.py`) and checks that
     every file is there and none is far too small. GitHub drops a job that
     got no machine within 15 minutes, which happens with Macs; it is started
     again for up to four hours. Any other failure stops the release;
   - **publish** drafts the GitHub release with all files, tags the commit
     they were built from, brings it into `main` (by a merge if `main` moved
     on) and publishes. The tag starts the Flathub and Homebrew updates.

   If build or publish fails, use "Re-run failed jobs" on the same run:
   packages already built are kept. If the source needs a fix, push it, wait
   for CI and start the release again; the version is still free.

   - `-f without_macos=true` publishes without waiting for the Macs, for an
     urgent fix. The macOS packages are added when they are built.
   - `-f dry_run=true` builds and checks everything and publishes nothing.
     Delete the `release/v…` branch it leaves.
   - Pushing a tag by hand builds no packages. To add or replace a file of a
     published release, run its workflow on the tag:
     `gh workflow run build-rpm.yml --ref v6.5.7`.
5. Compare the sizes of the release's files with the previous release's (the
   AppImage is about 120 MB). Apple Silicon has
   two DMGs: `sshPilot-macOS-<version>-aarch64.dmg` and
   `…-aarch64-vulkan.dmg` (GTK built with Vulkan plus MoltenVK; its run
   compiles GTK and takes longer).
   The app's own updater downloads the AppImage and the Windows installer by
   their exact names and checks them against the AppImage's `.sha256` file and
   GitHub's digest, so a missing or renamed file breaks updating.
6. `git pull`: the workflow committed to `main`.
7. A Flathub pull request opens on `flathub/io.github.mfat.sshpilot`. Merging
   it publishes the Flatpak; leave that to the user unless told otherwise.
