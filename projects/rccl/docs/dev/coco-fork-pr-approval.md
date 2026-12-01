# Run coco on a pull request from a fork

This guide is for maintainers with write access to ROCm/rocm-systems.

A pull request from a fork gets no secret from GitHub, so the normal coco
gate cannot run for it. A maintainer approves the run with a label. The
label is `rccl:approved-for-ci`. The runs use the permanent coco install on
Ruby and OCI. See `coco-permanent-install.md` in this folder.

## What you see on a fork pull request

- The check "RCCL PR gate" is red. Its message says that coco does not run
  from a fork pull request and that a maintainer adds the label.
- Where the branch rules wait for a check that has not reported, GitHub can
  show it as "Expected" and "Waiting for status to be reported". That is not
  an error. It means nobody approved the run yet.

## Steps

1. Open the pull request.
2. Open the "Files changed" tab. Read all changes. Read `.github/` and any
   workflow or script with extra care. See "What an approved run can reach".
3. Write down the commit SHA of the latest commit on the pull request.
4. In the right sidebar, click the gear icon next to "Labels".
5. Choose `rccl:approved-for-ci`. Close the menu.
6. Open the run "RCCL coco PR (fork)". The summary of its "Authorize" job
   shows the commit SHA that will run. If it is not the SHA from step 3,
   cancel the run. The fork pushed after your review. Review again.
7. Wait for the run to end. It posts the check "RCCL coco (label-approved)".
   Its summary shows the same SHA.
8. The workflow then re-runs the failed jobs of the fork's own "RCCL coco
   PR" run. Its "RCCL PR gate" reads the new check and turns green.

If the re-run did not happen (the notice in the "Re-run the fork gate" job
says why), open the fork's "RCCL coco PR" run and click "Re-run failed jobs".

Only people with write access or above can approve. The workflow checks the
person who added the label. If that person has no write access, the workflow
removes the label and fails with a message.

## Things to know

- A new push removes the label. The new commit has no approval, and the gate
  is red until a maintainer labels again. The check "RCCL coco
  (label-approved)" belongs to one commit. A later commit has no such check.
- The label ignores draft state. It also skips the change detection of the
  normal gate. A label always runs the cluster jobs. This is intended.
- "Re-run failed jobs" on the "RCCL coco PR (fork)" run reuses the old
  authorization. It does not check the person again.
- The workflow file `rccl-coco-pr-fork.yml` must exist on the base branch of
  the pull request for the label to start it there. GitHub's page says the
  event runs in the context of the default branch of the base repository. To
  be safe, merge the file to `develop` first, then to every other base branch
  that takes fork pull requests.
- Runs with the same pull request and commit queue and do not cancel.

## What an approved run can reach

The cluster builds and runs the fork's code as the runner user. That user
can read its own files, the permanent coco install, and the cluster `env`
file. That file holds a revocable coco API token and no database URL. With
the token, fork code can write false results to coco. Revoke the token on the
API Tokens page of coco if you suspect misuse. The run gets no GitHub secret.

The fork's code runs as the user that owns the install. It can write to the
install. A later pull request run that uses the install has the database URL
(`RCCL_COCO_DB_URL`) and the Hugging Face token (`HF_TOKEN`) in its
environment. The install checks (commit and `git status`) catch accidents and
naive tampering, not a determined attacker. A separate runner user for fork
runs is the structural fix. It is not part of this change.

The protection is your review before you add the label. The label workflow
runs from the base branch, so a fork cannot edit it. It never checks out the
fork's code on its own runner.

## GitHub's own approval setting is a separate control

The gate "RCCL PR gate" of a fork pull request comes from the fork's own
copy of `rccl-coco-pr.yml`, and a fork can edit that file. GitHub has a
repository setting, "Approval for running fork pull request workflows from
contributors". It decides if the workflows that a fork edits itself need a
click on "Approve workflows to run". That setting is the only control on
those files. The label does not change it and does not click that button.
Keep it on "Require approval for all external contributors". The gate does
not check where the "RCCL coco (label-approved)" check came from beyond its
app, because the fork controls its own gate job anyway.

## When the gate is red with "add the label"

That is the normal state of a fork pull request that nobody approved.
Review the changes and add the label.

## When a cluster job says "no permanent coco install"

The cluster has no usable permanent coco install. A fork run cannot check
out coco without a GitHub secret, so it stops.

1. Tell a coco maintainer which cluster the message names.
2. The coco maintainer installs coco on that cluster (the `coco-clusters`
   tool).
3. Re-run the failed jobs of the "RCCL coco PR (fork)" run.
