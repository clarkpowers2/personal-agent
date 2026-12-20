# Bot access and approval rules

## Scope
Each project is added one at a time. A project is not reachable until its entry below is complete and approved by the owner.

## Per-project credentials
- One GitHub fine-grained token per project, limited to that project's repository. Contents and pull requests only. No merge permission is needed or used.
- One Cloudflare API token per account, limited to the Workers named in that project. Start read-only. Write scope is added only when a deploy step is approved. Custom domains cannot be limited to specific Workers, so the token scope does not cover them.
- Tokens live only in `.env`, entered by the owner. Never in code, prompts, logs, or chat. Output shows only masked values.
- No token is shared across projects. The `gh` login on this machine is never given to the bot.

## Repository protection (set in GitHub, not in the bot)
- Branch rules on each project's default branch block direct pushes, force pushes, and deletion.
- The bot's code never calls a merge action.

## What the bot may do without asking
- Read files, run tests, run typecheck and lint.
- Create a branch named `bot/<topic>` from the project's default branch.
- Push that branch and open a pull request, only when the project's entry says branch builds are off in Settings → Builds.

## What needs the owner's yes, shown as an exact command first
- Every commit, with its message and identity.
- Pushing a branch when the project's entry says branch builds are on.
- Any deploy, publish, or Cloudflare build trigger.
- Any change to the default branch.
- Any change to billing, payments, or Stripe settings or keys.
- Any force push, history rewrite, or branch deletion.
- Any sign-in, sending of messages or email, spending money, or deleting data.

## Never
- Merge any pull request. The owner merges on GitHub only.
- Commit or print a secret, token, or `.env` value.
- Run install scripts from untrusted packages without review.
- Change a project's access rules or this file without the owner's yes.

## Per-project entry (fill in and approve)
- Project name and owner:
- Repository, default branch, and Cloudflare Worker names:
- Token scope granted (names only, not values):
- Branch builds on push: on or off (checked in Settings → Builds):
- Owner approval date:
