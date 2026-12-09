# M1 acceptance criteria → evidence

| Criterion | Evidence |
|---|---|
| `make lint && make test` pass in CI | Pass locally with `ASBX_REQUIRE_DOCKER=1`. `.github/workflows/ci.yml` runs the same commands; **its first CI run happens when you push** |
| create → exec → write → read → destroy | `sandboxd/tests/lifecycle.rs::create_exec_write_read_destroy` |
| Timeout: `killed:"timeout"` in < 2 s, no process left | `limits.rs::exec_timeout_kills_process_group` (a background and a foreground `sleep`; asserts elapsed < 2 s and neither process survives) |
| Memory hog → `killed:"oom"` | `limits.rs::memory_hog_reports_oom` (also checks that a plain SIGKILL isn't misreported as OOM) |
| Fork bomb contained, sandbox destroyable | `limits.rs::fork_bomb_is_contained_and_sandbox_destroyable` (killed in time, same sandbox usable again, pids limit restored, a fresh sandbox works) |
| No outbound TCP or DNS | `network.rs::no_outbound_tcp_or_dns` (TCP, `getaddrinfo`, `getent`, no routes, no interface up) |
| `../etc/passwd`, `/etc/passwd`, symlink escape → `invalid_path` | `files.rs::rejects_dotdot_absolute_and_symlink_escape` (file and directory symlinks, GET and PUT) |
| 10 MB stdout → ≤ cap, `truncated:true` | `limits.rs::output_capped_with_head_and_tail` (also checks the head and tail are kept) |
| Idempotency key → same sandbox | `lifecycle.rs::idempotency_key_returns_same_sandbox` (sequential and 4 concurrent) |
| Every integration test asserts no managed containers remain | `h.assert_no_leaks()` at the end of each test; the harness also force-removes leftovers on panic |
| Python client round trip | `orchestrator/tests/test_client_roundtrip.py` (sync and async, against a real sandboxd process) |
| Cold-start JSON committed; p50/p99 in PROGRESS.md | `bench/results/sandbox-start-20261209-4974ec9.json`; see [results.md](results.md) |

## Failure paths (task test plan)
| Path | Test |
|---|---|
| Unknown sandbox id, foreign container name | `lifecycle.rs::unknown_and_foreign_ids_are_not_found` |
| Docker unreachable (socket missing; socket refusing) | `lifecycle.rs::docker_unreachable_is_backend_error` |
| Image missing (and nothing left behind) | `lifecycle.rs::missing_image_is_image_not_found_and_leaves_nothing` |
| Exec on a destroyed sandbox | `lifecycle.rs::create_exec_write_read_destroy` |
| Oversized file, full workspace, missing file, directory | `files.rs::size_limits_are_enforced`, `files.rs::missing_files_and_directories` |
| Host env never reaches a sandbox | `test_client_roundtrip.py::test_sync_round_trip` (fake key in sandboxd's env) |
| Retry after client timeout (idempotency) | `api::tests::idempotent_retry_after_client_timeout_reuses_the_sandbox` |
| Kill works with a full `/tmp`; OOM per exec; stray signals | `limits.rs::timeout_kill_works_with_tmp_full`, `limits.rs::oom_attribution_is_per_exec`, `lifecycle.rs::sandbox_survives_stray_signals_and_is_removed_if_killed` |
