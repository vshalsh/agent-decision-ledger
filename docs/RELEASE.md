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

## 2. Prepare the content

Everything that changes a file happens here, before anything is reproduced.

1. Pin the base image. Read the digest from a machine that can reach the registry and add it to
   the `FROM` line of `Dockerfile.reproduce`, keeping the tag:

   ```sh
   docker buildx imagetools inspect python:3.12.11-bookworm
   # FROM python:3.12.11-bookworm@sha256:<the digest printed as "Digest:">
   ```

2. Set the version in `pyproject.toml`, `CITATION.cff` and `.zenodo.json` to the same value,
   and give the release a section in `CHANGELOG.md`. Leave out the DOI: it does not exist yet.
3. If tests were added or removed since `bench/expected/` was written, write it again
   ([REPRODUCING.md](../REPRODUCING.md#expected-test-outcomes)), in one go or pass by pass.
4. If a committed result is out of date, regenerate it in a commit that says what changed.
   The commit inside a result file (`environment.commit`) is always an earlier one: the file
   was committed after the run.
5. Merge, and wait until every CI job on `main` is green, `reproduce` included.

## 3. Reproduce the exact commit, then tag it

```sh
git switch main && git pull --ff-only
git status --porcelain                                   # must print nothing
commit=$(git rev-parse HEAD); echo "$commit"             # the commit to be tagged
scripts/reproduce-in-container.sh governed "runs/$commit-container-governed"
scripts/reproduce-in-container.sh all "runs/$commit-container-all"
sudo .venv/bin/python -B scripts/reproduce.py --tier all --out "runs/$commit-machine-all"
git status --porcelain                                   # must still print nothing
test "$(git rev-parse HEAD)" = "$commit" && echo unchanged
```

`.venv` is the environment of REPRODUCING.md, "One command", installed from the lock files of
this commit. Each of the three runs must **exit 0** and print `REPRODUCED at` with this commit. The container
runs add `commit not checked` and the number of skipped tests, because the image has no Git; the wrapper read the
commit from the clean checkout. The third run must add nothing: no skipped tests and no Python version, which means a full
clone, root and Python 3.12. The citation rests on the third run, in which `reproduce.py` itself read the commit and
the state of the tree from Git. Any other status, also `REPRODUCED WITH LOCAL CHANGES` or `REDUCED`,
is not enough. If something differs, find out why, fix it through section 2, and repeat
this section on the new commit. Any new commit, however small, means repeating it.

Then tag that commit and publish the release:

```sh
git tag -a v0.1.0 -m "v0.1.0" "$commit"                  # -s instead of -a if you have a signing key
git push origin v0.1.0
gh release create v0.1.0 --verify-tag --title "v0.1.0" --notes-file NOTES.md
```

`NOTES.md` is a file you write, outside the repository. Attach the
`reproduction-report.json` files to the release if you want them public. Zenodo archives the
source archive of the tag, not attached files.

Never move or reuse a published tag. A correction is a new version.

## 4. Record the DOI in a follow-up commit

Wait until Zenodo shows the archived release. It assigns two DOIs: one for this version and one
("all versions") that always leads to the newest.

One further commit on `main`, which touches citation text and nothing else:

1. `CITATION.cff`: `doi:` with the version DOI, and `date-released:`.
2. `README.md`, section "Reproducing the evidence": the version DOI, the tag and the commit.

**The commit that contains the DOI comes after the tag.** The tagged commit and the archive
therefore do not contain their own DOI. That cannot be avoided, because the DOI is assigned to
content that already exists. It is acceptable because the follow-up commit changes no code, script, test
or result, which anyone can check with `git diff --stat v0.1.0 main` right after it, and because
the DOI leads to the archive, not the other way round. Do not move the tag to include it.

**The manuscript cites the tagged commit and the version DOI**: tag `v0.1.0`, the full hash from
`git rev-parse 'v0.1.0^{commit}'`, and the DOI of this version, not the one for all versions. It does not cite the
follow-up commit.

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
so `reproduce.py` run from it reports `REPRODUCED AT AN UNKNOWN COMMIT` and exits 5. This comparison is what
connects the two. After it, `ADL_SOURCE_COMMIT` may be set to the commit, for either way of running.
`sudo` drops the variable unless it is passed on its own command line:

```sh
cd archive/*/
commit=$(git -C ../../tag rev-parse HEAD)
ADL_SOURCE_COMMIT=$commit scripts/reproduce-in-container.sh governed
sudo env "ADL_SOURCE_COMMIT=$commit" .venv/bin/python -B scripts/reproduce.py --tier all   # with its own .venv
```

The report then names the commit with `commit not checked` and exits 0 if nothing differed. Any
hash would be accepted there, so such a result is only as good as the comparison above and whoever
made it. It supplements the run from the tagged checkout in section 3 and does not replace it.
