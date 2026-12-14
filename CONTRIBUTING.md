# Contributing to BusinessMark

There are three ways to contribute:

1. **Submit a score** to the leaderboard. See [leaderboard/README.md](leaderboard/README.md).
2. **Suggest a test scenario** in plain English. Open a "Test scenario" issue. You do not need to
   write any JSON. Maintainers may turn good scenarios into tasks.
3. **Add a community pack** of new tasks (below).

All benchmark content is synthetic. Do not include real people, companies, emails, phone
numbers, account IDs or any personal data. Use invented names, `.example` domains, 555 phone
numbers and documentation IP ranges.

## Add a community pack

Community packs live in `packs/community/<pack-id>/`. They are not part of the official score.

1. Copy the template:

   ```bash
   cp -r packs/community/_template packs/community/<pack-id>
   ```

   `<pack-id>`: 3-41 characters, lowercase letters, digits and `-`, starting with a letter.

2. Edit `pack.toml`: set `id` to `<pack-id>` and change `name`. Keep `license = "CC-BY-4.0"`.
   Define your domains with `[[domains]]`.

3. Write your tasks in `tasks/*.json`. Every `task_id` starts with `<pack-id>-`. Start from the
   example task. Each task needs an `oracle_trajectory` that scores 100 and a
   `broken_baseline_trajectory` that scores 25 or less. Every critical check and safety gate
   names the SOP line it enforces in `grounded_by`. See the checklist in
   `packs/community/_template/README.md`.

4. Run both checks locally. Both must PASS:

   ```bash
   python3 harness/bm.py pack check packs/community/<pack-id>
   python3 tools/community_pack.py check packs/community/<pack-id>
   ```

5. Open a pull request that changes only your `packs/community/<pack-id>/` folder. CI runs the
   same checks with `main`'s code and comments PASS or FAIL on the PR. A maintainer reviews the
   content before merging.

A pack PR must not change `harness/`, `tools/`, `.github/`, official packs or other folders. A
pack contains data files only (`.json`, `.md`, `.toml`, `.csv`, `.txt`). Code, binaries,
symlinks and license files are rejected.

## License

By contributing a pack or a scenario, you agree that it is licensed under
[CC BY 4.0](LICENSES/CC-BY-4.0.txt), like the rest of `packs/`. Code contributions are licensed
under [Apache-2.0](LICENSE).

## Code changes

For changes to the harness, grader or tools, open an issue first. Run the tests before you open
a pull request:

```bash
python3 -m pytest -q harness/test_harness.py tests/
```
