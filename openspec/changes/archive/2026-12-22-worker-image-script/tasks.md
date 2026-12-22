# Tasks

## 1. Recipe

- [x] 1.1 Block the metadata service in `warm-cache.sh` for every account except root, on IPv4 and IPv6, and test it.
- [x] 1.2 Remove `WARM_SRC_OWNER` from the script, its tests and the documentation.

## 2. Script

- [x] 2.1 Add `build` with a lock, a clean start, the gate check and the clean-up of a failed run.
- [x] 2.2 Add `prune` with the pins from the deployment TOML and a dry run by default.
- [x] 2.3 Test both against a fake EC2 boundary and the SDK's request model.

## 3. Rights and documentation

- [x] 3.1 Add `deploy/iam/image-build-policy.json` and test its scope.
- [x] 3.2 Replace the manual build steps with the script and document the retention rule.
