# Cutting an archived release

Steps for the repository owner. They end with a tagged release that Zenodo archives under a
DOI, and a manuscript that cites one commit. None of them has been carried out yet: there is no
tag, no archive and no DOI.

## 1. Once, before the first release

1. Log in to <https://zenodo.org> with the GitHub account that owns the repository, open
   the GitHub page of the Zenodo account settings, and switch on `vshalsh/agent-decision-ledger`. Only releases
   published after that are archived.
2. Check the author data. `CITATION.cff` and `.zenodo.json` name Vishal Sharma as the sole author,
   with the same ORCID iD. Zenodo reads `.zenodo.json` and then ignores `CITATION.cff`. Keep the
   `creators` list there: without it Zenodo would derive the authors from the Git history. The
   correspondence email is in `notes`, because Zenodo's creator entries have no email field.

## 2. Freeze the evidence

1. Decide which commit the manuscript cites. It must contain the code *and* the committed
   results. The commit inside a result file (`environment.commit`) is always an earlier one:
   the file was committed after the run.
2. On that commit, with a clean working tree:

   ```sh
   scripts/reproduce-in-container.sh governed reproduction-governed
   scripts/reproduce-in-container.sh all reproduction-all
   ```

   Both must exit 0. If a field differs, do not release. Find out why, and either fix the code
   or regenerate the result file in a reviewed commit that says what changed.
3. For custody results, also check that the library is the one that was measured:
   `git rev-parse HEAD:decision_ledger` should equal `environment.decision_ledger_tree` in
   `bench/custody/results/*.json`. If it does not, regenerate them or say so in the manuscript.
4. Pin the base image. Read the digest from a machine that can reach the registry and add it to
   the `FROM` line of `Dockerfile.reproduce`, keeping the tag:

   ```sh
   docker buildx imagetools inspect python:3.12.11-bookworm
   # FROM python:3.12.11-bookworm@sha256:<the digest printed as "Digest:">
   ```

   Run step 2 again with it.
5. Set the version in `pyproject.toml`, `CITATION.cff` and `.zenodo.json` to the same value,
   and give the release a section in `CHANGELOG.md`.
6. Merge, and wait until every CI job on `main` is green, `reproduce` included.

## 3. Release

```sh
git switch main && git pull --ff-only
git status --porcelain              # must print nothing
git tag -a v0.1.0 -m "v0.1.0"       # -s instead of -a if you have a signing key
git push origin v0.1.0
gh release create v0.1.0 --verify-tag --title "v0.1.0" --notes-file NOTES.md
```

`NOTES.md` is a file you write, outside the repository. Attach the two
`reproduction-report.json` files to the release if you want them public. Zenodo archives the
source archive of the tag, not attached files.

Never move or reuse a published tag. A correction is a new version.

## 4. Record the DOI

Zenodo assigns two DOIs: one for this version and one ("all versions") that always leads to the
newest. **The manuscript cites the version DOI**, because it stands for fixed content.

1. `CITATION.cff` on `main`: `doi:` with the version DOI, and `date-released:`.
2. `README.md`, section "Reproducing the evidence": the version DOI, the tag and the commit.
3. Manuscript: version DOI, tag `v0.1.0` and the full commit hash from
   `git rev-parse 'v0.1.0^{commit}'`.

This commit comes after the tag, so the archived copy does not contain its own DOI. That is
expected. Do not move the tag to change it.

## 5. Check the archive against the tag

Download the zip from the Zenodo record. Compare its checksum with the one on the record page,
then its content with the tag:

```sh
md5sum agent-decision-ledger-v0.1.0.zip       # compare with the checksum on the Zenodo page
mkdir archive && unzip -q agent-decision-ledger-v0.1.0.zip -d archive
git clone --branch v0.1.0 https://github.com/vshalsh/agent-decision-ledger tag
git -C tag rev-parse HEAD                     # the commit the manuscript cites
diff -r --exclude=.git tag archive/*/ && echo "archive equals tag"
```

File names on Zenodo may differ slightly. `diff` must print nothing. The archive has no `.git`,
so `reproduce.py` run from it reports the commit as unknown; this comparison is what connects
the two.
