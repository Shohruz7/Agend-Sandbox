# M12 decisions

- **2026-12-24, plan for M12a approved by the human,** with full autonomy for the development steps. The paid recording stays with the human.
- **The Begin Patch format is converted to a unified diff,** and git still applies it, so both formats share git's checks.
- **An `@@` header only decides between several places that match.** Text that fits in one place is placed there. If the header doesn't settle it, the patch is refused: a wasted turn costs less than an edit in the wrong function that is reported as a success.
- **File and folder clashes are checked before git runs,** for both formats. Git finds them only while writing, when other files have already changed. If a write still fails half way, the error says so.
- **The tool's description is unchanged.** The model sends the other format whatever it says.
- **Conversations are not shortened:** ADR 0007, M12a amendment.

## M12b, first half
- **Build volumes get new names on every attempt.** Docker keys XFS quotas by path: a volume recreated under a removed one's name has no limit.
- **The packages are counted as they leave the volume,** because a sparse file takes no room there but tar writes all its zeros.
- **The base check runs the config's `test` command and the pipeline's own `python -m pytest`,** and needs at least one test to report. The pipeline's checks only ever use the second.
- **Names that differ only in case or Unicode form are refused.** On macOS a link could take a folder's place and point the host at your own files.
- **The run id is generated and stored in `fix.json`;** `--run-dir` only chooses the folder.
