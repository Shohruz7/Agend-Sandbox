# M2 acceptance criteria → evidence

| Criterion | Status | Evidence |
|---|---|---|
| Defaults to `runsc`; an unknown runtime exits with an error naming it and the available ones | ✅ | `config::tests::default_listens_on_unix_socket_with_gvisor`; `docker::tests::missing_runtime_error_names_it_and_the_alternatives`; `test_client_roundtrip.py::test_refuses_to_start_on_a_runtime_docker_lacks` (real binary, Docker without runsc) |
| Proof from inside the sandbox that it runs under gVisor | ✅ | `lifecycle.rs::runtime_is_really_in_effect` (`uname -r` ends in `-gvisor` under runsc, and doesn't under runc) |
| Hardening read-back under runc and runsc | ✅ | `lifecycle.rs::hardening_flags_are_in_effect` (in-sandbox checks plus `docker inspect` of every §6.2 flag) |
| All M1 tests and the Python round trip pass under runsc; differences documented | ✅ | `RUNTIME=runsc make test` in the Lima VM; differences in the ADR 0002 M2 amendment |
| Escape suite 12/12 under runc and runsc | ✅ local / ⏳ CI | 12/12 under runc (Docker Desktop) and runsc (Lima VM): `escape-{runc,runsc}-20261209-bcf1ae2.json`. CI runs it in both jobs from the next push |
| Each escape test proves the attack ran and was blocked | ✅ | Every attack has a positive control (see E5); contained = test passed **and** evidence recorded (`bench/tests/test_escape_report.py`) |
| `make vm-up` builds the VM from the checked-in config; `RUNTIME=runsc make test` passes | ✅ | `dev/lima/gvisor.yaml`, `dev/gvisor/install-runsc.sh` |
| Green CI run of the gvisor job; `nightly.yml` | ✅ job / ⏳ nightly | `test-gvisor` green on PR #2 (run 48263233796): gVisor `release-20261130.0` on the x86 hosted runner (ubuntu-26.04), all Docker tests ran, no skips, 0 leaks. `nightly.yml` written (escape suite under gVisor, daily and manual, and on PRs that change it); its first run is on this PR after the push |
| Escape results files committed; E5 cites them | ✅ | `bench/results/escape-runc-20261209-bcf1ae2.json`, `escape-runsc-20261209-bcf1ae2.json` (the `bb5eac2` pair is superseded); `docs/benchmarks.md` E5 |
| ADR 0010 accepted; ADR 0001 amended | ✅ | `docs/adr/0010-network-policy.md`; ADR 0001 "Amendment 2026-12-09" |
| No managed containers left after any test | ✅ | `assert_no_leaks()` in every integration test; 0 leaked on both Docker hosts |
| `make lint` and `make test` pass in CI | ✅ | PR #2 run 48263233796: `lint-and-test` (runc) and `test-gvisor` (runsc) both green |
