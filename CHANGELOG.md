# Changelog

This changelog records released source history. It is not deployment,
runtime, or qualification evidence: a merge is neither a release nor a
deployment, and a released section is not a deployment record.

The version, this file and the release tag are maintained by
[release-please](https://github.com/googleapis/release-please) from merged
conventional commits on `main`; [CONTRIBUTING.md](CONTRIBUTING.md#releases)
owns the release boundary. Do not edit a released section by hand.

## [0.28.0](https://github.com/mikomiel/ci-burst/compare/v0.27.0...v0.28.0) (2027-01-02)


### Added

* **deploy:** mount one CA file in the refresh smoke run ([#524](https://github.com/mikomiel/ci-burst/issues/524)) ([50042f6](https://github.com/mikomiel/ci-burst/commit/50042f6a33844d4c3a66ea6a4334c1b926635733))
* **export:** send a message when a watched type becomes cheaper ([#510](https://github.com/mikomiel/ci-burst/issues/510)) ([a2e28b4](https://github.com/mikomiel/ci-burst/commit/a2e28b4162abb9dec6b5b432f2fda02347d4121e))


### Fixed

* **controller:** report no expiry refusal for a worker that already ends ([#508](https://github.com/mikomiel/ci-burst/issues/508)) ([846d9ac](https://github.com/mikomiel/ci-burst/commit/846d9ac74b6432ecc554804f85330c89c2e5abff))
* **deploy:** name jq when it is missing ([#478](https://github.com/mikomiel/ci-burst/issues/478)) ([ffd9983](https://github.com/mikomiel/ci-burst/commit/ffd9983a6c9b0bf86f196171d8292cd7d4a509e8))
* **export:** append event lines in place instead of replacing the file ([#523](https://github.com/mikomiel/ci-burst/issues/523)) ([1210732](https://github.com/mikomiel/ci-burst/commit/12107326f83e51c9bb830f1e36eef59f5bbfeee0))
* **router:** refuse a stopped router that already has the new type ([#512](https://github.com/mikomiel/ci-burst/issues/512)) ([5250035](https://github.com/mikomiel/ci-burst/commit/5250035b1374a14d74fb1a7a174cf2c083e264d0))
* **state:** create a new ledger in one transaction ([#477](https://github.com/mikomiel/ci-burst/issues/477)) ([78b1b6c](https://github.com/mikomiel/ci-burst/commit/78b1b6c7ddc5e577bcbfad1b3e954d675859fa18))


### Performance

* **worker:** start the job without waiting for unused work ([#517](https://github.com/mikomiel/ci-burst/issues/517)) ([0130a51](https://github.com/mikomiel/ci-burst/commit/0130a5114bd3d2e29f3f5749a3963e00dfbc3fc6))

## [0.27.0](https://github.com/mikomiel/ci-burst/compare/v0.26.0...v0.27.0) (2026-12-31)


### Added

* **controller:** let the configuration alone decide the fleet size ([#505](https://github.com/mikomiel/ci-burst/issues/505)) ([59e4385](https://github.com/mikomiel/ci-burst/commit/59e4385119a5e9aa2eb99508a35ac50fddf10868))
* **controller:** prefer a cheaper instance type from the list ([#496](https://github.com/mikomiel/ci-burst/issues/496)) ([eeb2907](https://github.com/mikomiel/ci-burst/commit/eeb290740241a36147d584b0179e8d1588d627e0))
* **export:** report when a type that is not in use becomes cheaper ([#499](https://github.com/mikomiel/ci-burst/issues/499)) ([dea9f61](https://github.com/mikomiel/ci-burst/commit/dea9f611cb98f55b9a2cf9c5ee8a456a08336055))
* **export:** send optional messages when the budget or router state changes ([#497](https://github.com/mikomiel/ci-burst/issues/497)) ([e7f5599](https://github.com/mikomiel/ci-burst/commit/e7f5599ff86ab742b99da0015fca381a0a595e86))
* **release:** publish the Python package on PyPI ([#503](https://github.com/mikomiel/ci-burst/issues/503)) ([56e2910](https://github.com/mikomiel/ci-burst/commit/56e29104b4d5dd1c00437ac182c92e3f1e52bc9d))


### Fixed

* **forgejo:** read every page of the runner list ([#506](https://github.com/mikomiel/ci-burst/issues/506)) ([4c77814](https://github.com/mikomiel/ci-burst/commit/4c77814349a63978beaae218b01b134c2d20db70))

## [0.26.0](https://github.com/mikomiel/ci-burst/compare/v0.25.0...v0.26.0) (2026-12-30)


### Added

* **config:** support mounted token files for Forgejo credentials ([#458](https://github.com/mikomiel/ci-burst/issues/458)) ([f69e401](https://github.com/mikomiel/ci-burst/commit/f69e401839383e8d8874d2783a70f55496baceaf))
* **worker-image:** install acl and masked nginx-light ([#438](https://github.com/mikomiel/ci-burst/issues/438)) ([2aea33f](https://github.com/mikomiel/ci-burst/commit/2aea33fb6ac93038bf175d835a22fc08082f763c))


### Fixed

* **config:** accept digest-pinned Docker worker labels ([#449](https://github.com/mikomiel/ci-burst/issues/449)) ([755a15e](https://github.com/mikomiel/ci-burst/commit/755a15e1fc043271724e1e37748fb0a683af3ba3))
* **config:** resolve duplicate token file paths and document upgrade ([#459](https://github.com/mikomiel/ci-burst/issues/459)) ([540f692](https://github.com/mikomiel/ci-burst/commit/540f692246625110c8ce5af0980460564467cdf2))
* **deps:** update openspec and resolve tar 8.2.3 without an override ([#457](https://github.com/mikomiel/ci-burst/issues/457)) ([29d4610](https://github.com/mikomiel/ci-burst/commit/29d46101a1157cebe25fb98c59f0f1593742f446))
* **export:** refuse outputs that name the configuration history ([#464](https://github.com/mikomiel/ci-burst/issues/464)) ([31c266c](https://github.com/mikomiel/ci-burst/commit/31c266c9f813de40e0d1da4ddb1f27d547a5ae48))
* **pause:** tell the operator to run as root ([#462](https://github.com/mikomiel/ci-burst/issues/462)) ([3824791](https://github.com/mikomiel/ci-burst/commit/3824791d25ad41cf81d6f0cd929d7c05acd21e43))
* reject unsafe registration-prune and queue-seen state ([#455](https://github.com/mikomiel/ci-burst/issues/455)) ([ea7f969](https://github.com/mikomiel/ci-burst/commit/ea7f969738b9bcaaac4872c7afe16f66b77ec6ea))
* require the IPv4 default route for worker egress ([#456](https://github.com/mikomiel/ci-burst/issues/456)) ([32f0418](https://github.com/mikomiel/ci-burst/commit/32f041842031f8867b0f5a8bf813c99295d31c74))
* **worker-image:** verify the lock still names the live file ([#463](https://github.com/mikomiel/ci-burst/issues/463)) ([f0e69cb](https://github.com/mikomiel/ci-burst/commit/f0e69cb7a597532ef74b2c31986a43577486d701))

## [0.25.0](https://github.com/mikomiel/ci-burst/compare/v0.24.3...v0.25.0) (2026-12-26)


### Added

* **export:** publish whether the router runs ([#437](https://github.com/mikomiel/ci-burst/issues/437)) ([b6de950](https://github.com/mikomiel/ci-burst/commit/b6de950f9b4008df05da9d6a0bd37358337c8127))


### Fixed

* **aws:** classify the c8g and r8g families as non-burstable ([#433](https://github.com/mikomiel/ci-burst/issues/433)) ([387d74c](https://github.com/mikomiel/ci-burst/commit/387d74c8ff559bcee8302bb893f3d8b2af7c9393))
* **config:** limit the values that are filled into the bootstrap ([#436](https://github.com/mikomiel/ci-burst/issues/436)) ([4353331](https://github.com/mikomiel/ci-burst/commit/4353331186760d269f74c1872a0657d9fa315ca8))

## [0.24.3](https://github.com/mikomiel/ci-burst/compare/v0.24.2...v0.24.3) (2026-12-26)


### Fixed

* **bootstrap:** register the labels of the deployment configuration ([#428](https://github.com/mikomiel/ci-burst/issues/428)) ([8650faa](https://github.com/mikomiel/ci-burst/commit/8650faac9db61dea11e9372a5dff7813090900d6))
* **controller:** leave out a pool that rejected a worker for the rest of the pass ([#424](https://github.com/mikomiel/ci-burst/issues/424)) ([7ac35f7](https://github.com/mikomiel/ci-burst/commit/7ac35f7c4abb5b9391400e9112215e2102f1682b)), refs [#398](https://github.com/mikomiel/ci-burst/issues/398)
* exit 2 with the nothing-was-changed message when the configuration file is missing ([#418](https://github.com/mikomiel/ci-burst/issues/418)) ([83c62c6](https://github.com/mikomiel/ci-burst/commit/83c62c61e9c48deced7f7650c56c5c0e30117118))
* **export:** accept a console marker only at the start of its line ([#427](https://github.com/mikomiel/ci-burst/issues/427)) ([733e254](https://github.com/mikomiel/ci-burst/commit/733e254c9e5f5dcdf4a2396f8b09bdf7ab9d9810))
* refuse export options that name the same file ([#423](https://github.com/mikomiel/ci-burst/issues/423)) ([40fd7b3](https://github.com/mikomiel/ci-burst/commit/40fd7b30877b538b4de64ed8117c9afdeef6c783))
* **router:** drop other forwarded traffic and forward only after the rules exist ([#426](https://github.com/mikomiel/ci-burst/issues/426)) ([09dea2a](https://github.com/mikomiel/ci-burst/commit/09dea2a9dbb203df224dd5575583d1f61163f0c5)), refs [#394](https://github.com/mikomiel/ci-burst/issues/394)

## [0.24.2](https://github.com/mikomiel/ci-burst/compare/v0.24.1...v0.24.2) (2026-12-26)


### Fixed

* accept a trailing Z in --until on Python 3.10 ([#412](https://github.com/mikomiel/ci-burst/issues/412)) ([e49581c](https://github.com/mikomiel/ci-burst/commit/e49581c25c8ead769b39332ae290b1ba40c07ca5))
* **iam:** limit console reads to owned instances ([#417](https://github.com/mikomiel/ci-burst/issues/417)) ([b28a502](https://github.com/mikomiel/ci-burst/commit/b28a502c3b57a3332c1fd134e849a7ebfd36c2cc))

## [0.24.1](https://github.com/mikomiel/ci-burst/compare/v0.24.0...v0.24.1) (2026-12-25)


### Fixed

* **export:** refuse an output path that is the ledger or the configuration ([#389](https://github.com/mikomiel/ci-burst/issues/389)) ([bd70550](https://github.com/mikomiel/ci-burst/commit/bd70550c5b53bdc6d7bc152ddc22f72a1c28f33f))
* **image:** publish the pin from the host's own copy of the settings ([#413](https://github.com/mikomiel/ci-burst/issues/413)) ([296f942](https://github.com/mikomiel/ci-burst/commit/296f9429fa0235e4be6c51edeef10eebe942f8ef)), refs [#391](https://github.com/mikomiel/ci-burst/issues/391)
* read state files and the forge token strictly ([#414](https://github.com/mikomiel/ci-burst/issues/414)) ([8dccadb](https://github.com/mikomiel/ci-burst/commit/8dccadb01fc7017b699f59e51aa794eccecda636))
* **settings:** say that a setting can be missing ([#376](https://github.com/mikomiel/ci-burst/issues/376)) ([55f53af](https://github.com/mikomiel/ci-burst/commit/55f53af12a440c00aa25eaae3028e6baa3f76ead))
* **status:** report unknown usage as null when the ledger is unreadable ([#390](https://github.com/mikomiel/ci-burst/issues/390)) ([8465343](https://github.com/mikomiel/ci-burst/commit/8465343af37ae18169cc805aacfdbabba101f94d))

## [0.24.0](https://github.com/mikomiel/ci-burst/compare/v0.23.0...v0.24.0) (2026-12-25)


### Added

* **controller:** send no launch request during an operator pause ([#372](https://github.com/mikomiel/ci-burst/issues/372)) ([a99f5d4](https://github.com/mikomiel/ci-burst/commit/a99f5d4fe16ff1bdc93bc9e8631137752a8b1b37))
* **deploy:** add a script that creates an AWS identity and installs its key ([#368](https://github.com/mikomiel/ci-burst/issues/368)) ([8606980](https://github.com/mikomiel/ci-burst/commit/8606980231d1007fa3e0cf2849397b1a5e296272))
* **deploy:** pause and resume launches with a host program ([#373](https://github.com/mikomiel/ci-burst/issues/373)) ([74957f9](https://github.com/mikomiel/ci-burst/commit/74957f912a6195f40ad23c82c9f8c61337fc6e35))
* **report:** show the operator pause in metrics, page and sample alert ([#374](https://github.com/mikomiel/ci-burst/issues/374)) ([3f97552](https://github.com/mikomiel/ci-burst/commit/3f97552b7dc1c4d4541950a99e747b0ea3b296fb))


### Performance

* **controller:** do not read settled operations in a timed pass ([#370](https://github.com/mikomiel/ci-burst/issues/370)) ([005e2fe](https://github.com/mikomiel/ci-burst/commit/005e2fee5c7c431e9de7f1af5e355f3b941a845f))

## [0.23.0](https://github.com/mikomiel/ci-burst/compare/v0.22.0...v0.23.0) (2026-12-25)


### Added

* **iam:** limit the tag keys of the image-build identity ([2f54de2](https://github.com/mikomiel/ci-burst/commit/2f54de2f92912c62d907aa54438ca2c4212e9512))
* **image:** add an optional scheduled refresh of the worker image ([#365](https://github.com/mikomiel/ci-burst/issues/365)) ([2a25dd6](https://github.com/mikomiel/ci-burst/commit/2a25dd65a1f020be2ea31c68b0748ae637addd62))
* **image:** read refresh inputs from a file and add a check ([#364](https://github.com/mikomiel/ci-burst/issues/364)) ([820b37b](https://github.com/mikomiel/ci-burst/commit/820b37bb47d86d7aa551a9ec2fbdf1e4a1d24433))
* **router:** list the router sizes and add a script that changes the type ([#362](https://github.com/mikomiel/ci-burst/issues/362)) ([5b28590](https://github.com/mikomiel/ci-burst/commit/5b28590f785315f948a903eb43b0817fd6c351ac))


### Fixed

* **image:** refuse a second image build instead of ending the first ([#356](https://github.com/mikomiel/ci-burst/issues/356)) ([ebabdc0](https://github.com/mikomiel/ci-burst/commit/ebabdc0703fc3a54b2a334308af124cc56fadc69))
* **runner:** end a worker whose job was cancelled ([#359](https://github.com/mikomiel/ci-burst/issues/359)) ([7b57819](https://github.com/mikomiel/ci-burst/commit/7b578191f45d16bb566ec9b26679d950a0fb1cfd))

## [0.22.0](https://github.com/mikomiel/ci-burst/compare/v0.21.0...v0.22.0) (2026-12-24)


### Added

* **export:** publish the outcome of the last apply pass ([#351](https://github.com/mikomiel/ci-burst/issues/351)) ([bafd3ee](https://github.com/mikomiel/ci-burst/commit/bafd3eebd53884e99aae4170ba02d4efc258a38d)), refs [#331](https://github.com/mikomiel/ci-burst/issues/331)
* **image:** install checksum-pinned actionlint and zizmor ([#349](https://github.com/mikomiel/ci-burst/issues/349)) ([4f239af](https://github.com/mikomiel/ci-burst/commit/4f239af3f0968b726aa8011514cc441449a23d19))
* **prerequisites:** accept a fallback type with more memory ([#354](https://github.com/mikomiel/ci-burst/issues/354)) ([ffa8f29](https://github.com/mikomiel/ci-burst/commit/ffa8f298e787d079c562acccbf4f3a6d5c67b7c2))


### Fixed

* **runner:** let an interrupted job report its result ([#352](https://github.com/mikomiel/ci-burst/issues/352)) ([573c4ce](https://github.com/mikomiel/ci-burst/commit/573c4ce2fefa18d340fa463ab89fa183df284d81))

## [0.21.0](https://github.com/mikomiel/ci-burst/compare/v0.20.0...v0.21.0) (2026-12-24)


### Added

* **bootstrap:** register the provider label aws ([#339](https://github.com/mikomiel/ci-burst/issues/339)) ([caad7ef](https://github.com/mikomiel/ci-burst/commit/caad7efd848656e8d796bfeecd6ba773bd2107ac))
* **report:** chart the workers in use and the cost of each day ([#348](https://github.com/mikomiel/ci-burst/issues/348)) ([d3cd2f6](https://github.com/mikomiel/ci-burst/commit/d3cd2f65fff2f998c4f9d9423edf8d651af7611a))

## [0.20.0](https://github.com/mikomiel/ci-burst/compare/v0.19.0...v0.20.0) (2026-12-24)


### Added

* **controller:** accept up to 16 workers ([#343](https://github.com/mikomiel/ci-burst/issues/343)) ([91fc035](https://github.com/mikomiel/ci-burst/commit/91fc03511700294f98d81f4b275b38f72a1781d9))

## [0.19.0](https://github.com/mikomiel/ci-burst/compare/v0.18.0...v0.19.0) (2026-12-23)


### Added

* **settings:** preview and apply a change of four operator settings ([#317](https://github.com/mikomiel/ci-burst/issues/317)) ([ce79f55](https://github.com/mikomiel/ci-burst/commit/ce79f55b000d31c0b797d3b98b6d12d8df9c4634))


### Fixed

* **budget:** refuse a damaged launch request and keep its reservation ([#319](https://github.com/mikomiel/ci-burst/issues/319)) ([71cfeef](https://github.com/mikomiel/ci-burst/commit/71cfeef1d517ed00663e9f94e4d7ed0c1c75749d)), refs [#238](https://github.com/mikomiel/ci-burst/issues/238)

## [0.18.0](https://github.com/mikomiel/ci-burst/compare/v0.17.0...v0.18.0) (2026-12-23)


### Added

* **cli:** add explain and report a truthful reap outcome ([#296](https://github.com/mikomiel/ci-burst/issues/296)) ([877cb9e](https://github.com/mikomiel/ci-burst/commit/877cb9ec3026c51517a2e1c9356e3b965f90d05b))
* **export:** keep a history of configuration changes ([#300](https://github.com/mikomiel/ci-burst/issues/300)) ([afaa884](https://github.com/mikomiel/ci-burst/commit/afaa884df6e739e15566d2cd2264449ab551f97c))
* help to move the workers to another Region ([#314](https://github.com/mikomiel/ci-burst/issues/314)) ([b9466f4](https://github.com/mikomiel/ci-burst/commit/b9466f46fce1c89b5a794d5723dad4a45a8567e9))
* **image:** refresh the warm worker image in one command ([#310](https://github.com/mikomiel/ci-burst/issues/310)) ([aeb1128](https://github.com/mikomiel/ci-burst/commit/aeb112802a9dea6cb54f79d0bc808811e2c5dc94))
* **report:** add a read-only page with settings, history and estimated cost ([#305](https://github.com/mikomiel/ci-burst/issues/305)) ([5b80354](https://github.com/mikomiel/ci-burst/commit/5b80354277c84f7c6ec8fbcbcb41984098b3e07c))


### Fixed

* **bootstrap:** read the registration token in the worker's own Region ([#315](https://github.com/mikomiel/ci-burst/issues/315)) ([f4e8220](https://github.com/mikomiel/ci-burst/commit/f4e8220a4b969359994b551a8f4d2a66dc061a9d))
* close the ledger connection and tighten the image record checks ([#303](https://github.com/mikomiel/ci-burst/issues/303)) ([24e8912](https://github.com/mikomiel/ci-burst/commit/24e8912463d7222d4b6961aaf55d51823e325741)), refs [#231](https://github.com/mikomiel/ci-burst/issues/231)
* **deploy:** publish only a bounded regular metrics file ([#308](https://github.com/mikomiel/ci-burst/issues/308)) ([0c0fbc8](https://github.com/mikomiel/ci-burst/commit/0c0fbc8efb7645df269612044e1c8e5ba38914ae))
* **iam:** let the scaler launch only tagged Spot instances ([#297](https://github.com/mikomiel/ci-burst/issues/297)) ([f43ca7d](https://github.com/mikomiel/ci-burst/commit/f43ca7dbe05ae09a0ab7070eaf494bb69260b05c))
* **image:** read a result after the login prompt and outlast a proxy limit ([#312](https://github.com/mikomiel/ci-burst/issues/312)) ([df1c692](https://github.com/mikomiel/ci-burst/commit/df1c692c7d61eb679ad6fda31efac448caaaaa09))
* **ledger:** keep the spend when the budget window length changes ([#309](https://github.com/mikomiel/ci-burst/issues/309)) ([367aa49](https://github.com/mikomiel/ci-burst/commit/367aa495a6842b127f28a939ddba211f4289df88)), refs [#301](https://github.com/mikomiel/ci-burst/issues/301)

## [0.17.0](https://github.com/mikomiel/ci-burst/compare/v0.16.0...v0.17.0) (2026-12-23)


### Added

* **image:** promote a version that differs only in the image ([#292](https://github.com/mikomiel/ci-burst/issues/292)) ([0da9d99](https://github.com/mikomiel/ci-burst/commit/0da9d999d388059c730ee61f50d2361e1189697e))
* **refresh:** run a pinned release image instead of a build of main ([#294](https://github.com/mikomiel/ci-burst/issues/294)) ([956e1b3](https://github.com/mikomiel/ci-burst/commit/956e1b3f9944c578007819a3004205d1febe5991))


### Fixed

* **iam:** grant the Spot request read that close-intent needs ([#290](https://github.com/mikomiel/ci-burst/issues/290)) ([4d5b0b4](https://github.com/mikomiel/ci-burst/commit/4d5b0b46cfd8b0bb63f8f5c03d19c83817063235))

## [0.16.0](https://github.com/mikomiel/ci-burst/compare/v0.15.1...v0.16.0) (2026-12-22)


### ⚠ BREAKING CHANGES

* `ci-burst image` is no longer a command, and the loader refuses an `[image]` table like any unknown one.

### Added

* close an unresolved launch on evidence and accept more definite errors ([#284](https://github.com/mikomiel/ci-burst/issues/284)) ([a6fa514](https://github.com/mikomiel/ci-burst/commit/a6fa5149794d8b944af3de4437a4621cae86b29f))
* **image:** add a script that builds and prunes worker images ([#283](https://github.com/mikomiel/ci-burst/issues/283)) ([aba5c58](https://github.com/mikomiel/ci-burst/commit/aba5c5840d04d72e558d14d574dfc2ad1d86f26c))


### Fixed

* **export:** keep the console evidence of a run when a read fails ([#286](https://github.com/mikomiel/ci-burst/issues/286)) ([697e2e9](https://github.com/mikomiel/ci-burst/commit/697e2e946748b1715d70bfbe38b46de801e01aa9))
* isolate a failed price read and end a batch at the pass deadline ([#285](https://github.com/mikomiel/ci-burst/issues/285)) ([651753f](https://github.com/mikomiel/ci-burst/commit/651753f98feb8ed6410f68ac39f7245fd6416f2f))
* **refresh:** clean up failed runs and stop on TERM ([#277](https://github.com/mikomiel/ci-burst/issues/277)) ([1e463f5](https://github.com/mikomiel/ci-burst/commit/1e463f5fa8e990a2dde1844261d69d114bfd6d91))
* **runner:** close the bootstrap exit, Spot notice and timeout gaps ([#276](https://github.com/mikomiel/ci-burst/issues/276)) ([76455c8](https://github.com/mikomiel/ci-burst/commit/76455c866b707b9f60831f7ff2d8da6e16a01d44))


### Refactor

* remove the automated worker-image pipeline ([#280](https://github.com/mikomiel/ci-burst/issues/280)) ([106cde8](https://github.com/mikomiel/ci-burst/commit/106cde8b42ab3eb86a5f3cf5faaf8df3cb743f2b))

## [0.15.1](https://github.com/mikomiel/ci-burst/compare/v0.15.0...v0.15.1) (2026-12-22)


### Fixed

* **prune:** continue past a registration that cannot be deleted ([#274](https://github.com/mikomiel/ci-burst/issues/274)) ([5200609](https://github.com/mikomiel/ci-burst/commit/5200609ea117bfe702dfde87e1e4899eabf6ae5a))

## [0.15.0](https://github.com/mikomiel/ci-burst/compare/v0.14.0...v0.15.0) (2026-12-22)


### Added

* **release:** publish the controller image with each release ([#269](https://github.com/mikomiel/ci-burst/issues/269)) ([8a06464](https://github.com/mikomiel/ci-burst/commit/8a064644bc8abf428f072e102ddf04220338139a))


### Fixed

* **forgejo:** accept a registration that never sent its labels ([#271](https://github.com/mikomiel/ci-burst/issues/271)) ([32cdcf0](https://github.com/mikomiel/ci-burst/commit/32cdcf01bee6dd3caf4a84346a12cf6a0d6fd059))

## [0.14.0](https://github.com/mikomiel/ci-burst/compare/v0.13.1...v0.14.0) (2026-12-22)


### Added

* **controller:** launch only for jobs that waited min_queue_wait_seconds ([#262](https://github.com/mikomiel/ci-burst/issues/262)) ([c58745b](https://github.com/mikomiel/ci-burst/commit/c58745b50ae13077b6fc884ff28c830551479978))
* **prune:** delete ended workers' offline registrations by id and age ([#149](https://github.com/mikomiel/ci-burst/issues/149)) ([#261](https://github.com/mikomiel/ci-burst/issues/261)) ([a0d1491](https://github.com/mikomiel/ci-burst/commit/a0d14910243a532381ab6a0d763754a31f2f20de))


### Fixed

* **refresh:** read the retained set strictly and fail on a short keep list ([#258](https://github.com/mikomiel/ci-burst/issues/258)) ([495e05b](https://github.com/mikomiel/ci-burst/commit/495e05b54bc7020d73f2491b9a7538fd7bcc312d)), closes [#257](https://github.com/mikomiel/ci-burst/issues/257)

## [0.13.1](https://github.com/mikomiel/ci-burst/compare/v0.13.0...v0.13.1) (2026-12-04)


### Fixed

* **runner-image:** install and verify shfmt ([#251](https://github.com/mikomiel/ci-burst/issues/251)) ([2a89d64](https://github.com/mikomiel/ci-burst/commit/2a89d64934abe54d76820079af3ee00a72ce8c64))

## [0.13.0](https://github.com/mikomiel/ci-burst/compare/v0.12.1...v0.13.0) (2026-12-03)


### Added

* **controller:** hold admission after repeated futile launches ([#229](https://github.com/mikomiel/ci-burst/issues/229)) ([891a845](https://github.com/mikomiel/ci-burst/commit/891a845bc6d52f32e27254bc30ec69fcbc307d0b)), closes [#139](https://github.com/mikomiel/ci-burst/issues/139)


### Fixed

* **export:** read an ended worker console again until it is published ([#247](https://github.com/mikomiel/ci-burst/issues/247)) ([dd3ffe8](https://github.com/mikomiel/ci-burst/commit/dd3ffe899ffe73e439f3ffe4d3c40928f7d27e75))
* **forgejo:** accept an idle runner registration as connected ([#242](https://github.com/mikomiel/ci-burst/issues/242)) ([73dcac5](https://github.com/mikomiel/ci-burst/commit/73dcac54370ae14d46cbb57ad798155b635d622c)), closes [#239](https://github.com/mikomiel/ci-burst/issues/239)
* **image:** the build row owns its archive and its basis hashes ([#220](https://github.com/mikomiel/ci-burst/issues/220)) ([f2e797f](https://github.com/mikomiel/ci-burst/commit/f2e797fa3060843a4b8a706796774d25651e4b81)), closes [#200](https://github.com/mikomiel/ci-burst/issues/200) [#201](https://github.com/mikomiel/ci-burst/issues/201)
* **image:** the deployment file stays authoritative for every image command ([#223](https://github.com/mikomiel/ci-burst/issues/223)) ([c61b07f](https://github.com/mikomiel/ci-burst/commit/c61b07f83581c4e4602678778c5b02022d8ae24b)), closes [#202](https://github.com/mikomiel/ci-burst/issues/202)

## [0.12.1](https://github.com/mikomiel/ci-burst/compare/v0.12.0...v0.12.1) (2026-11-25)


### Fixed

* **aws:** refuse SDK errors while the worker adapter builds its session and clients ([#180](https://github.com/mikomiel/ci-burst/issues/180)) ([#215](https://github.com/mikomiel/ci-burst/issues/215)) ([75afeb0](https://github.com/mikomiel/ci-burst/commit/75afeb0f4830830e973288d62ac771101f9e4fb4))
* **config:** the worker lifetime has one clock ([#138](https://github.com/mikomiel/ci-burst/issues/138)) ([#218](https://github.com/mikomiel/ci-burst/issues/218)) ([138bfa5](https://github.com/mikomiel/ci-burst/commit/138bfa5b12d08aab9c18d0af1619c5ed284873bc))
* **controller:** refuse a resume more than 900 s after the intent ([#230](https://github.com/mikomiel/ci-burst/issues/230)) ([8464575](https://github.com/mikomiel/ci-burst/commit/8464575278d7df4aea49f53a9898bf344b06d65e))
* **image:** a console read refused at the deadline ends the build CONSOLE_BLIND ([#203](https://github.com/mikomiel/ci-burst/issues/203)) ([#212](https://github.com/mikomiel/ci-burst/issues/212)) ([08c887c](https://github.com/mikomiel/ci-burst/commit/08c887c72baf6955bfc64a9505d3285b555e05c2))
* **image:** keep plain status at exit 0 when the check-time write fails ([#208](https://github.com/mikomiel/ci-burst/issues/208)) ([#210](https://github.com/mikomiel/ci-burst/issues/210)) ([5d12e5d](https://github.com/mikomiel/ci-burst/commit/5d12e5d5d358cd5b94f7953e68fb9fadbf101dc6))
* **image:** pin_change omits the pin line's trailing comment ([#198](https://github.com/mikomiel/ci-burst/issues/198)) ([#211](https://github.com/mikomiel/ci-burst/issues/211)) ([80f06ba](https://github.com/mikomiel/ci-burst/commit/80f06ba6c865d9664ed91abb7456f938e4ac7f6c))
* **image:** promote refuses a state that the file it plans from no longer names ([#199](https://github.com/mikomiel/ci-burst/issues/199)) ([#217](https://github.com/mikomiel/ci-burst/issues/217)) ([e8dd2f2](https://github.com/mikomiel/ci-burst/commit/e8dd2f230120a77f20ac2b9a79d7a46f5656d51c))
* **image:** recover a hot SQLite journal under the writer lock ([#194](https://github.com/mikomiel/ci-burst/issues/194)) ([#213](https://github.com/mikomiel/ci-burst/issues/213)) ([b9627bc](https://github.com/mikomiel/ci-burst/commit/b9627bc53888886d80e81ad1a749b4a031d2df04))

## [0.12.0](https://github.com/mikomiel/ci-burst/compare/v0.11.0...v0.12.0) (2026-11-22)


### Added

* **aws:** add the image-build provider ([#175](https://github.com/mikomiel/ci-burst/issues/175)) ([95702d4](https://github.com/mikomiel/ci-burst/commit/95702d4589869af18324432bdae14f2481d0c521))
* **forgejo:** read the image source with a dedicated token ([#174](https://github.com/mikomiel/ci-burst/issues/174)) ([bfe81a1](https://github.com/mikomiel/ci-burst/commit/bfe81a1c0c29841aeca086f7a8a934a517828198))
* **iam:** add the image-build role policy and its tests ([#170](https://github.com/mikomiel/ci-burst/issues/170)) ([5d0f137](https://github.com/mikomiel/ci-burst/commit/5d0f137e013e3fdfdbfb2e673eb507fa9650312b))
* **image:** build pipeline - bounded passes, supervisor, reconcile, events ([#187](https://github.com/mikomiel/ci-burst/issues/187)) ([ba40a84](https://github.com/mikomiel/ci-burst/commit/ba40a84df577a31101bec1e3485d0a4986dc4d93))
* **image:** image plan, run, status and promote commands (tasks 6.1-6.7) ([#188](https://github.com/mikomiel/ci-burst/issues/188)) ([71a5211](https://github.com/mikomiel/ci-burst/commit/71a521169cb36036ba9361f1980e826540eb15eb))
* **image:** marker reader, inert version check, failure bounds, deletion rule ([#186](https://github.com/mikomiel/ci-burst/issues/186)) ([369d78c](https://github.com/mikomiel/ci-burst/commit/369d78cfbdaa98c72acff7d701b517bc2dcbe720))
* **image:** pure build inputs - basis digest, build decision, user data ([#182](https://github.com/mikomiel/ci-burst/issues/182)) ([0ec0c48](https://github.com/mikomiel/ci-burst/commit/0ec0c48e2a6f01f6fcfb560cf77a8718407bab24))


### Fixed

* **forgejo:** refuse raw parser errors and truncated bodies ([#179](https://github.com/mikomiel/ci-burst/issues/179)) ([82238d3](https://github.com/mikomiel/ci-burst/commit/82238d3f423cd85500f6d18fb8c9cc43b628e3b3))
* **image:** cover strip_components in the basis digest ([#191](https://github.com/mikomiel/ci-burst/issues/191)) ([60a88ab](https://github.com/mikomiel/ci-burst/commit/60a88ab4421b5146b5ff22f5537540fec916654d)), closes [#185](https://github.com/mikomiel/ci-burst/issues/185)
* **image:** promote preview plans as the write would after resolving a pending row ([#193](https://github.com/mikomiel/ci-burst/issues/193)) ([77d80fb](https://github.com/mikomiel/ci-burst/commit/77d80fb43ad18724aefcae809217195b2208556a))
* **image:** protect the promoted image and bind gate evidence to the launch ([#196](https://github.com/mikomiel/ci-burst/issues/196)) ([2c044e2](https://github.com/mikomiel/ci-burst/commit/2c044e212b088ca555abede437d711ab977dca26))

## [0.11.0](https://github.com/mikomiel/ci-burst/compare/v0.10.0...v0.11.0) (2026-11-18)


### Added

* **config:** add the optional strict image tables ([#169](https://github.com/mikomiel/ci-burst/issues/169)) ([15afa88](https://github.com/mikomiel/ci-burst/commit/15afa88899fb2f78a4836dc761793c6f7b3e12b2))
* **image:** add a separate image build state file ([#168](https://github.com/mikomiel/ci-burst/issues/168)) ([ad5bf75](https://github.com/mikomiel/ci-burst/commit/ad5bf75e751f20acc924129596a60ab0bbc6f812))

## [0.10.0](https://github.com/mikomiel/ci-burst/compare/v0.9.0...v0.10.0) (2026-11-17)


### Added

* **export:** publish the instance type in worker events ([#165](https://github.com/mikomiel/ci-burst/issues/165)) ([9847730](https://github.com/mikomiel/ci-burst/commit/9847730d6082ac133e0afa9d1b94600fa1b449af))

## [0.9.0](https://github.com/mikomiel/ci-burst/compare/v0.8.0...v0.9.0) (2026-11-16)


### Added

* **image:** add an optional warm-cache layer and one cache environment ([#159](https://github.com/mikomiel/ci-burst/issues/159)) ([dee803d](https://github.com/mikomiel/ci-burst/commit/dee803d8cf350e231ecb773fd9d3b4ddbb7a3743))


### Fixed

* **runner:** limit ptrace before the claim loop polls ([#151](https://github.com/mikomiel/ci-burst/issues/151)) ([3eb3d1e](https://github.com/mikomiel/ci-burst/commit/3eb3d1ecd26d154dee050e222f71ecfff61530a1))

## [0.8.0](https://github.com/mikomiel/ci-burst/compare/v0.7.0...v0.8.0) (2026-11-15)


### Added

* **controller:** subtract recent launches from waiting demand ([#147](https://github.com/mikomiel/ci-burst/issues/147)) ([1dbeb23](https://github.com/mikomiel/ci-burst/commit/1dbeb236265b31f3676fd7c6e9e10f566ca1e515)), closes [#137](https://github.com/mikomiel/ci-burst/issues/137)
* **runner:** end an idle worker after a bounded claim window ([#146](https://github.com/mikomiel/ci-burst/issues/146)) ([da59b51](https://github.com/mikomiel/ci-burst/commit/da59b517036d7bf6f586f79fbffbe243a1cb4407))

## [0.7.0](https://github.com/mikomiel/ci-burst/compare/v0.6.0...v0.7.0) (2026-11-14)


### Added

* **worker:** publish a marker when the Spot interruption notice arrives ([#133](https://github.com/mikomiel/ci-burst/issues/133)) ([3f2a1e3](https://github.com/mikomiel/ci-burst/commit/3f2a1e39ddede6e149dae65aa9622d8ddd037e35))


### Fixed

* **refresh:** retain a bounded set of image tags ([#134](https://github.com/mikomiel/ci-burst/issues/134)) ([802b96c](https://github.com/mikomiel/ci-burst/commit/802b96cfc790e879104e014689c2424e2de62353))

## [0.6.0](https://github.com/mikomiel/ci-burst/compare/v0.5.1...v0.6.0) (2026-11-13)


### Added

* **observe:** record a bounded fleet snapshot per apply pass ([#130](https://github.com/mikomiel/ci-burst/issues/130)) ([3b0be80](https://github.com/mikomiel/ci-burst/commit/3b0be80b766be317384a2fe6837bd216078317a7))

## [0.5.1](https://github.com/mikomiel/ci-burst/compare/v0.5.0...v0.5.1) (2026-11-13)


### Fixed

* **deploy:** normalise engine image IDs across prefix forms ([#128](https://github.com/mikomiel/ci-burst/issues/128)) ([5aa08ff](https://github.com/mikomiel/ci-burst/commit/5aa08ffae5f0f3603304937f0649037fcaf4b96e))

## [0.5.0](https://github.com/mikomiel/ci-burst/compare/v0.4.0...v0.5.0) (2026-11-13)


### Added

* **deploy:** publish deployment state after each refresh ([#123](https://github.com/mikomiel/ci-burst/issues/123)) ([98f0e12](https://github.com/mikomiel/ci-burst/commit/98f0e128ba8f91405ffc043d23c65cdf9f025521))

## [0.4.0](https://github.com/mikomiel/ci-burst/compare/v0.3.0...v0.4.0) (2026-11-13)


### Added

* **aws:** bound provider reads and report an interrupted pass ([#118](https://github.com/mikomiel/ci-burst/issues/118)) ([278d10b](https://github.com/mikomiel/ci-burst/commit/278d10b226885ac4f2e6ea503d5a779b43f07655))
* **cost:** report burstable CPU-credit exposure in plan evidence ([#115](https://github.com/mikomiel/ci-burst/issues/115)) ([87f1bfb](https://github.com/mikomiel/ci-burst/commit/87f1bfbebe2b42625f0e29161274ca04e0212260))
* **deploy:** record immutable build inputs for built artefacts ([#116](https://github.com/mikomiel/ci-burst/issues/116)) ([76d4d3a](https://github.com/mikomiel/ci-burst/commit/76d4d3aaa13c6326902254109d1b22102d8c7178))


### Fixed

* **aws:** refuse a malformed inventory instead of reading it as empty ([#120](https://github.com/mikomiel/ci-burst/issues/120)) ([2831d2b](https://github.com/mikomiel/ci-burst/commit/2831d2bf7c1e3756aa3b49f959ba3159e2e70b47))
* **aws:** resolve a mixed not-found instance batch per identifier ([#103](https://github.com/mikomiel/ci-burst/issues/103)) ([01b3204](https://github.com/mikomiel/ci-burst/commit/01b320440cf467367ea3c823d876421521758213))
* **cleanup:** report a degraded cleanup result and its evidence ([#106](https://github.com/mikomiel/ci-burst/issues/106)) ([d0cecff](https://github.com/mikomiel/ci-burst/commit/d0cecff8e6e7e8b60fcdb30e351f7d4ac8d0e0a8))
* **controller:** refuse a foreign deployment scope and report batch headroom ([#105](https://github.com/mikomiel/ci-burst/issues/105)) ([019091c](https://github.com/mikomiel/ci-burst/commit/019091cef0886b5635ade80b6291863e01327bf8))
* **cost:** freeze admitted cost inputs and bill the minimum once ([#111](https://github.com/mikomiel/ci-burst/issues/111)) ([4f4717d](https://github.com/mikomiel/ci-burst/commit/4f4717d6c900b385f76708d381a067765f823b8b))
* **export:** observe bounded evidence during a supported drain ([#112](https://github.com/mikomiel/ci-burst/issues/112)) ([cf14861](https://github.com/mikomiel/ci-burst/commit/cf14861aedd8e2791e52f497f591aeb4779e76f5))
* **prerequisites:** treat an enabled source-destination check as drift ([#104](https://github.com/mikomiel/ci-burst/issues/104)) ([5c39db3](https://github.com/mikomiel/ci-burst/commit/5c39db38d7e8b81724e6864703d6f13389b89532))
* **worker:** preserve the one-job process result through cleanup ([#110](https://github.com/mikomiel/ci-burst/issues/110)) ([8a83e98](https://github.com/mikomiel/ci-burst/commit/8a83e988a755ff1836797e38c333a8dfb3f87277))

## [0.3.0](https://github.com/mikomiel/ci-burst/compare/v0.2.0...v0.3.0) (2026-11-12)


### Added

* **config:** allow ordered instance-type pools beside zones ([#78](https://github.com/mikomiel/ci-burst/issues/78)) ([037fa5f](https://github.com/mikomiel/ci-burst/commit/037fa5f5de2e2f5c2a4eeed62dc7aa1d7f0f7f75))
* **config:** raise the concurrency ceiling to twelve ([#70](https://github.com/mikomiel/ci-burst/issues/70)) ([3eba851](https://github.com/mikomiel/ci-burst/commit/3eba85139c3c18150fa213727c4ada04765df076))
* **cost:** settle tracked worker cost against the allowance ([#73](https://github.com/mikomiel/ci-burst/issues/73)) ([0a9f1f6](https://github.com/mikomiel/ci-burst/commit/0a9f1f6bf7f8b869f3d0e0ea25bfcdccc0e5f65f))
* **deploy:** record the worker image build recipe ([#75](https://github.com/mikomiel/ci-burst/issues/75)) ([645364b](https://github.com/mikomiel/ci-burst/commit/645364b109a02c488217d459d3cbefbcf2dcdaaf))
* **export:** surface worker console evidence as events and metrics ([#69](https://github.com/mikomiel/ci-burst/issues/69)) ([098359c](https://github.com/mikomiel/ci-burst/commit/098359cabaf2014246ee347ab1655f537cd28ee3))
* **router:** ship the optional in-VPC router as a deployment artefact ([#68](https://github.com/mikomiel/ci-burst/issues/68)) ([657dae8](https://github.com/mikomiel/ci-burst/commit/657dae855fb268d0505e4a14929e6853a134579d))


### Fixed

* **aws:** treat an exhausted Spot quota as a definite refusal ([#72](https://github.com/mikomiel/ci-burst/issues/72)) ([e4bf73f](https://github.com/mikomiel/ci-burst/commit/e4bf73f28b8228a5bc914a5fc3150786ebc9b202))
* **ci:** recognise the generated release PR without a review ([#113](https://github.com/mikomiel/ci-burst/issues/113)) ([d8a9c17](https://github.com/mikomiel/ci-burst/commit/d8a9c17373686b20302cdd76896e43a3d6086200))
* **deploy:** refresh the image on a cleanup-only host ([#64](https://github.com/mikomiel/ci-burst/issues/64)) ([22a0db5](https://github.com/mikomiel/ci-burst/commit/22a0db5cc1797eb8e56b359a524d8dd1057b801d))
* **runner:** make the repository bootstrap the deployed template user data ([#66](https://github.com/mikomiel/ci-burst/issues/66)) ([ca17763](https://github.com/mikomiel/ci-burst/commit/ca17763d3d90d5f36e50b2134c550d9f19feff4b))
* **runner:** run the job with the fleet's umask ([#65](https://github.com/mikomiel/ci-burst/issues/65)) ([abe5092](https://github.com/mikomiel/ci-burst/commit/abe5092ebd83b4a6daa21f508cb467ae3f1f7df6))

## [0.2.0] - 2026-11-11

### Added

- Run a bounded fleet of up to four workers ([#59](https://github.com/mikomiel/ci-burst/pull/59)).

### Fixed

- A terminated unrecorded instance stops blocking admission ([#54](https://github.com/mikomiel/ci-burst/pull/54)).

### Documentation

- How to prove the cleanup identity terminates ([#55](https://github.com/mikomiel/ci-burst/pull/55)).
- The policy names the subnets the deployment may use ([#56](https://github.com/mikomiel/ci-burst/pull/56)).
- Record the shipped stage and archive the delivered change ([#61](https://github.com/mikomiel/ci-burst/pull/61)).

### CI

- Report a stale generated Unreleased section ([#58](https://github.com/mikomiel/ci-burst/pull/58)).

## [0.1.0] - 2026-11-10

### Added

- Add the bounded AWS Spot controller ([#4](https://github.com/mikomiel/ci-burst/pull/4)).
- Add ordered availability-zone fallback to the Spot launch ([#25](https://github.com/mikomiel/ci-burst/pull/25)).
- Add container image and independent apply/reap units ([#24](https://github.com/mikomiel/ci-burst/pull/24)).
- Verify worker prerequisites against the deployment ([#37](https://github.com/mikomiel/ci-burst/pull/37)).
- Advertise the runner architecture label ([#38](https://github.com/mikomiel/ci-burst/pull/38)).
- Refresh the controller image from merged main ([#39](https://github.com/mikomiel/ci-burst/pull/39)).
- Report unit drift without installing anything ([#49](https://github.com/mikomiel/ci-burst/pull/49)).

### Fixed

- Read review status creators from the status list ([#3](https://github.com/mikomiel/ci-burst/pull/3)).
- Send the mandatory queue label filter and accept a null job list ([#28](https://github.com/mikomiel/ci-burst/pull/28)).
- Keep the dotenv filename out of the private-dns-name scan rule ([#27](https://github.com/mikomiel/ci-burst/pull/27)).
- Treat blocked status as the dependency signal ([#36](https://github.com/mikomiel/ci-burst/pull/36)).
- Run the units and the smoke on the host's MTU network ([#41](https://github.com/mikomiel/ci-burst/pull/41)).
- Measure quote freshness and release the allowance honestly ([#44](https://github.com/mikomiel/ci-burst/pull/44)).

### Documentation

- Propose bounded AWS Spot queue burst ([#1](https://github.com/mikomiel/ci-burst/pull/1)).
- Add a self-service AWS runner setup tutorial ([#5](https://github.com/mikomiel/ci-burst/pull/5)).
- Add runner setup follow-ups from live testing ([#22](https://github.com/mikomiel/ci-burst/pull/22)).
- Add the deployment walkthrough and control-plane policies ([#33](https://github.com/mikomiel/ci-burst/pull/33)).
- Add a changelog and the release boundary ([#23](https://github.com/mikomiel/ci-burst/pull/23)).
- Record the exclusive routing label and match the config example to it ([#46](https://github.com/mikomiel/ci-burst/pull/46)).
- Dependency-blocked work is not listed by the endpoint ([#47](https://github.com/mikomiel/ci-burst/pull/47)).
- Burst capacity joins the strong-ci pool ([#50](https://github.com/mikomiel/ci-burst/pull/50)).
- Size the window for launches, not for dispatches ([#51](https://github.com/mikomiel/ci-burst/pull/51)).

### CI

- Gate merges on exact-head Gandalf approval ([#2](https://github.com/mikomiel/ci-burst/pull/2)).
- Add dependency automation and document the merge scope ([#8](https://github.com/mikomiel/ci-burst/pull/8)).
- Relay review events to the review gate ([#26](https://github.com/mikomiel/ci-burst/pull/26)).
- Build the container image without credentials ([#45](https://github.com/mikomiel/ci-burst/pull/45)).
