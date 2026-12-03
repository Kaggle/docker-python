# CI helpers

## Automated fix attempts for `main` failures

When the Jenkins pipeline fails on `main`, `post { failure }` runs `kagent_fix_failure.py`. The
script asks a KAgent coding agent (AgenticWorkflowService, `POST /api/tasks` on
`agents.dev.kaggle.net`) to fix the failure and open a PR for dockerops to review.

- Every shell step in the `Jenkinsfile` goes through `trackedSh(name, script)`. It keeps a copy of
  the step's output, and when the step fails it stashes the end of that output, so the agent gets
  the log even though it can't reach ci.kaggle.net.
- The agent is told to make no code change when the failure comes from infrastructure (registry
  rate limits, a full disk, the network, a lost agent).
- To avoid a storm of tasks, a failed step gets no new task while an earlier task for that step is
  still open or was created in the last 24h, and there are at most 2 tasks per 24h. Task IDs are
  kept in build variables (`KAGENT_TASK_ID`, `KAGENT_FAILURE_KEY`, `KAGENT_TASK_CREATED_AT`), and
  the next failing build reads them back.
- The hook never changes the build result: errors are logged as `[kagent] ...` and ignored.
- Other branches run it with `--dry-run`, which prints what would happen and calls nothing.

**Access:** the API sits behind IAP. The script authenticates with an ID token for the Jenkins
agent VM's service account (from the GCE metadata server). Set `KAGENT_IMPERSONATE_SA` to mint the
token as another service account through `gcloud` instead. That identity needs
`roles/iap.httpsResourceAccessor` on the agentic-workflow-service backend, configured in
`configs/cicd/networking/iap.tf` in kaggleazure. A failed or dry run prints the identity it used.

The reviewer, task owner, cap and cooldown are constants at the top of the script. Set
`KAGENT_GCHAT_SPACE_ID` to post task updates to a Google Chat space instead of DMing the owner.

Tests: `python3 -m unittest discover -s ci`
