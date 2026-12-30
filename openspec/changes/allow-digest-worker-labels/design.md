# Design

`ci_burst/config.py` `_LABEL` becomes `^[A-Za-z0-9][A-Za-z0-9._:/@-]{0,199}$`.
The labels are substituted into bootstrap user data and expanded unquoted in
`--labels ${WORKER_LABELS:?}`, so shell metacharacters, quotes, whitespace and
commas stay excluded. `@` is literal in that shell position.

`ForgejoObserver` already derives the query filter and `_worker_label_names()`
with `label.split(":", 1)[0]`, so `docker-build:docker://...@sha256:...` sends
`labels=docker-build` and matches a job whose `runs_on` is `["docker-build"]`.
`scripts/check_prerequisites.py` joins labels with commas without splitting on
colons, so multi-colon labels compare byte-for-byte.

Evidence gap: this change validates configuration and queue-filter mapping only.
Docker socket permissions and container IMDS reachability remain image and
launch-template concerns.
