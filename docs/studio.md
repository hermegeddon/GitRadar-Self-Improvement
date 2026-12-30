# GitRadar Studio

One local page for working through GitRadar: today's finds, your ideas, the library, interests and the run history.

```bash
python3 scripts/gitradar-studio.py serve --settings config/settings.json      # http://127.0.0.1:8823/
python3 scripts/gitradar-studio.py data --settings config/settings.json       # the page's data as JSON
```

- **Live, not a copy.** Every page load reads the latest daily run, the run folders, the library pages (`index.library_dir`), the idea briefs (`studio.ideas_dir`) and the settings. A value that is not there shows as unknown, never as zero.
- **Marks are real.** Marking a find (keys 1 to 4: useful, tried, not for me, already known) writes through the same outcome recorder as `mark`, with source `studio`. Undo takes the record back; changing a mark takes back the old one.
- **Defer / Watch** (D) moves a find to Deferred until a date or fresh activity brings it back to Review queue.
- **Route action** records an adoption spike, comparison or deep review under Activity → Routed actions. Queue for deep review leaves the discovery Review queue unchanged. Filing a task with the agent is optional.
- **Compare** labels upstream facts, model-derived text and human decisions. Save a rationale to reopen the trade-off from either detail page. Routed actions and saved comparisons survive an arrangement reset.
- **Skills & plugins** lists the parts of a repo. Mark each independently. Links found in manifests are unverified hints. A verified link records a human decision. The rubric chip shows an AI score out of 12.
- **Break into building blocks and coverage gaps** adds a capability breakdown to an idea check. On Evidence, use **Sanity check** to review earlier decisions or add a match to **Could build on**. On Plan, **Add gaps to Next steps** skips duplicates and gaps caused by an unavailable index. Undo removes the steps you just added.
- **Idea checks are real.** Running a check runs `gitradar-index.py idea-check` in the background with the same settings; its answer becomes the idea's evidence and the latest check. One check runs at a time.
- **Settings are real.** Interests (strong and light) and the radar's optional sources change the daily radar's settings file (`studio.radar_settings_path`); the "people asking" sources and "remember what idea checks showed" change the studio's own settings file. Every change is checked by the settings loader before it is written, a backup is kept, and undo writes the old value back.
- **New ideas are files.** "New idea" writes a short brief into `studio.ideas_dir`; undo moves that file into `.removed/` there, never deletes it, and only an idea made in the studio can be taken back from it.
- **Map** groups indexed repos by meaning. Rename regions, then use **Closest by meaning** in Discoveries and Library to compare neighbors. **Unmarked beside Useful** suggests finds to review, and **Near-twins** opens **Compare** for distinct repos. Save a `supersedes` or `competes_with` decision with your reasoning. To merge duplicate pages for the same repo, open **Possible duplicates** in Library. **Cross-region dreaming** combines trusted repos into proposals you can highlight, dismiss or promote to ideas with evidence.
- **Library merges are the library tool's.** Merging two pages runs `gitradar-library.py plan --transforms merge --keep PAGE.md`, records the owner's yes and applies it with a backup, in the library's quiet hours only; undo runs the tool's own undo. Search looks through every library page, not only the ones the page has loaded.
- **Ask agent and Send to build** go to your own agent (`studio.agent_url`, loopback only) with what you are looking at; Send to build asks it to file one Kanban task and shows the task id it filed.
- **Everything else you arrange** (idea order, status, steps, notes, collections, saved searches) is kept in the studio file (`studio.state_path`, mode 600).
- **Local only.** The server listens on 127.0.0.1, refuses any other host name, and every read of private data and every write needs the token the page was served with, so another web page open in the same browser cannot use it.
- The page carries its own fonts (Geist, SIL Open Font License 1.1) and icons (Tabler Icons, MIT); see `studio/assets/`.
- **In Hermes Desktop.** `studio/hermes-plugin/` is a small Desktop add-on (`hermes plugins install gitradar-studio`): a GitRadar row in the sidebar and a page that shows the studio from `http://127.0.0.1:8823` in the SDK's `SandboxedFrame` (loopback only; another local port can be set in the add-on's `studioUrl` storage key). The frame has an opaque origin, so the server opens its `/api/` answers, and only those, to `Origin: null`; the page itself, which carries the per-page token, never is, and every private read and every change still needs that token. Links that would open a new tab are handed to the add-on, which opens web addresses in your browser. When the server is not running the page says how to start it. `studio/hermes-plugin/desktop/check.sh /path/to/hermes-agent` proves the add-on against a Hermes Desktop source checkout through the desktop's real plugin loader, without changing that checkout.
