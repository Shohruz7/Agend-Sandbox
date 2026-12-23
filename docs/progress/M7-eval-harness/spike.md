# M7 step 1: one SWE-bench task in our sandbox (2026-12-23)

`pallets__flask-5014`, GitHub runner, gVisor, no model. Run 51380044763. Conclusions are in ADR 0009.

| Question | Answer |
|---|---|
| Do tests load the patched code? | Only with `/testbed` linked to `/workspace`; without it they load the image's old copy |
| Does the gold patch work in our sandbox? | Yes: the failing test passes, no listed passing test breaks |
| Does the official harness work there? | Yes: gold resolved; the empty patch isn't run and is counted apart |
| Does M6's pytest command work? | No: 59 of 59 existing tests error without `conftest.py`; plain pytest passes 59 of 59 |
| Missing tools | `rg` |
| Image | 1.15 GB compressed, 4.23 GB unpacked, pulled in 22 s |
| Repo setup / snapshot / create with restore | 0.48 s / 0.18 s / 0.37 s, for a 2 MB repo. One measurement of a small repo, not a benchmark |

The first run (51362883695) stopped before the sandbox step because of a mistake in the workflow.

**Not covered:** the other 11 repos, large repos, compiled projects, and the Django and SymPy runners.
