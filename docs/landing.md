# How work lands

Finished work is only useful to the next person once it is on the branch
everyone shares. How it gets there is the repo's decision, not Hivelane's:
Hivelane reads the repo's own settings on GitHub and follows them.

| The repo on GitHub | How work lands |
|---|---|
| Requires pull requests or checks on the shared branch | Pull requests. No Hivelane setting changes that |
| Has no such rule | The team chooses. Pull requests until it does |
| Cannot be read, or the answer is unclear | Pull requests |

| The repo is not on GitHub | How work lands |
|---|---|
| `origin` is a bare repository in a folder | Direct pushes. There is nowhere to open a pull request |
| `origin` is on another host, such as GitLab | The team chooses. Pull requests until it does |

Hivelane never pushes, merges or bypasses a rule itself.

## Choosing direct pushes

In a repo without rules, the team can let finished work go straight to the
shared branch. In the committed `.hivelane.toml`:

```toml
landing = "push"   # "pr" is the default
```

It is the team's setting, so it is read only from the project file; the same
key in someone's personal config is ignored. It is also only a preference:
the day the repo starts requiring pull requests or checks on GitHub, those win
and `landing = "push"` has no effect.

On a host other than GitHub, Hivelane cannot read the rules, so check that the
shared branch takes direct pushes before you choose them. It cannot see pull or
merge requests there either: work counts as landed once its commit is on the
shared branch. After a squash merge, which makes a new commit, say so with
`hivelane landing mark`.

## What is read

Hivelane asks through the [GitHub CLI](https://cli.github.com) (`gh`) with your
own login, on your machine, and only ever reads:

- **The repo**: its default branch, and whether auto-merge is allowed. GitHub
  tells only some logins about auto-merge; for the others it counts as off.
- **The branch's rules**: every active
  [ruleset](https://docs.github.com/en/rest/repos/rules#get-rules-for-a-branch)
  rule that applies to it, the organization's included. A pull request, status
  checks, a merge queue, required workflows and similar gates mean pull
  requests. Rules that only limit what a push may do (no force pushes, no
  deletion, signed commits, linear history) leave the choice open. A rule
  Hivelane does not know counts as a gate.
- **Classic branch protection**: whether the branch is protected and which
  checks it requires. The rest is visible to the repo's admins only, so for
  everyone else a protected branch whose details are hidden means pull
  requests.

The repo is the one `origin` points to, on github.com. An answer is reused for
five minutes, and a failed read is tried again after half a minute.

## When it says "use pull requests" and you expected a choice

The answer comes with its reason. The usual ones:

- **`gh` is not installed or not signed in.** Install it and run
  `gh auth login`.
- **There is no `origin` remote.**
- **`origin` may be GitHub under another name.** That covers GitHub Enterprise
  Server and SSH host aliases such as `git@github-work:acme/app.git`.
- **`origin` is a folder with a checkout in it.** Git refuses pushes to the
  branch that is open there. A bare repository is fine.
- **The branch does not exist on GitHub yet.** In a brand-new repo someone has
  to push the first commit before there is a branch to open a pull request
  against.
- **The branch is protected and only admins can read how.** Ask an admin, or
  use pull requests.
- **GitHub does not show branch rules for the repo on its plan.** This can
  happen with a private repo on a free plan.
- **GitHub could not be reached, answered too slowly, or its rate limit for
  your login is used up.** It is tried again.

## Pull requests

For work that lands by pull request, Hivelane looks at that one pull request:
whether it merged and into which branch, whether its checks pass, fail or are
still running, and whether a review is required, approved or asks for changes.
It asks GitHub whether the pull request merged rather than searching for the
commits, because a squash merge puts a new commit on the shared branch.
