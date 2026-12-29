## 1. Configuration and token loading

- [x] 1.1 Add `token_file`, mutual exclusivity at load time and same-path refusal.
- [x] 1.2 Add one secure loader for both Forgejo clients and same-token prune refusal.
- [x] 1.3 Update configuration, Forgejo, prune and CLI tests.

## 2. Deployment and documentation

- [x] 2.1 Mount read-only token files in the apply, prune and refresh artifacts.
- [x] 2.2 Update Dockerfile, configuration, container, deployment and observation docs.
- [x] 2.3 Run focused tests, lint, OpenSpec validation, policy checks and the pre-push scans.
