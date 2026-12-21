# Shipyard Kit (Assignment 3)

Small helper files for the assignment. None of this is Shipyard code, and there is no app to
deploy: Shipyard works on **a repository of your own** (see "Target Repository" in the assignment).

| Path | What it is | What you do with it |
|---|---|---|
| `templates/policy.yaml` | The rules your policy engine enforces: merge tiers, protected paths, re-run limits, comment caps, allowed actions | Copy to `.shipyard/policy.yaml` in your target repo. Replace the example protected paths with sensitive paths from your repo |
| `templates/labels.yml` | The only labels Shipyard may apply | Copy to `.shipyard/labels.yml` and create the same labels on GitHub |
| `templates/ci.yml` | An example GitHub Actions workflow (Python: a `lint` job and a `test` job) | Only if your repo has no CI yet: copy to `.github/workflows/ci.yml` and adapt |
| `scenario_playbook.md` | **Optional** recipes for creating each Coverage Checklist PR | Follow, adapt or ignore |
| `sample_events/` | Trimmed webhook payloads and a CI job log from an example repo | Build and unit-test your event parsing and log reducer before your webhook works |

## Creating the labels quickly

With the GitHub CLI (`gh`), from inside your target repo:

```bash
gh label create "ci:code-bug" --color d73a4a --description "CI failed because of a bug in the change"
# ...one line per entry in labels.yml
```

Or write a 10-line script that reads `labels.yml` and calls `POST /repos/{owner}/{repo}/labels`.

> Pravah Payments, and every company, person and key in these files, is fictional.
