# Releasing

`main` is the integration branch: merging a pull request runs the tests but does **not** deploy. The live site changes only when a GitHub Release is published.

## Pull requests

- Every change goes through a pull request; `main` is protected (required checks, one approval, resolved conversations, no force-push).
- Pull requests are **squash merged**: the PR title becomes the commit on `main` and the line in the release notes, so write it as a plain sentence ("Add candidate export", "Fix quota refund on refused claim").
- Give each pull request one label (`enhancement`, `bug`, `security`, `breaking`, `documentation`, `dependencies`, or `skip-changelog`) and the milestone of the release it belongs to.
- Auto-merge is on: once a pull request is approved, **Enable auto-merge** merges it when the checks pass.
- Fix conflicts by merging `main` into the branch locally, not with GitHub's "Update branch" button on conflicting files.

## Milestones

One milestone per version (`v0.3.0`, `v0.4.0`, ...). Issues and pull requests planned for that release get its milestone. A release is ready when its milestone has no open items; move unfinished items to the next milestone.

## Cutting a release

1. Check `main` is green in Actions.
2. **Releases → Draft a new release**, tag `vX.Y.Z` on `main` (new tag), title `vX.Y.Z`, **Generate release notes**, edit if needed.
3. **Publish release**. The CI/CD workflow runs the tests on the tag and deploys the frontend (GitHub Pages) and the backend (Hugging Face, once `HF_SPACE` is set).
4. Close the milestone.

Versions follow [semantic versioning](https://semver.org): `MAJOR.MINOR.PATCH`. Before 1.0, a minor bump can include breaking changes; label them `breaking`.

## Hotfixes

Merge the fix into `main` as usual, then publish a patch release (`v0.3.1`) straight away. For an urgent redeploy of the current `main` without a release, use **Actions → CI/CD → Run workflow** on `main`.
