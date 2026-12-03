# Hash-Helper — Design System (Indigo Studio)

Indigo Studio is the application's visual identity. It supersedes the earlier combined direction (Fluent Mist foundation, Graphite
Console table, Indigo accents). Reference: the *Indigo Studio* concept (concept C) of the Hash-Helper design concepts page. This
document describes what is implemented; `src/hash_helper/ui/tokens.py` is the single source of every colour and size.

## 1. Gap assessment (what U2 was, what Indigo Studio needs)

| Area | U2 (Fluent Mist + Graphite Console) | Indigo Studio | Verdict |
|---|---|---|---|
| Accent | Azure `#1B5FD6` / `#5EA3FF` | Indigo `#4F46E3` / `#928FFF` | replace |
| Neutrals | Cool blue-grey | Indigo-tinted: `#F3F4FA` page, `#FFFFFF` rail and cards; dark `#0F1018` page, `#13141E` rail, `#1A1C29` cards | replace |
| Navigation | A tab bar over a heavy single-file panel | Left sidebar (224 px, collapses to 56 px icon rail), grouped, brand at the top, status card at the foot | replace |
| Page structure | Flat panels on the window | Breadcrumb + 25 px title + subtitle, content as bordered cards on the page colour | replace |
| Depth | None (flat, 1 px lines) | Cards: 14 px radius, hairline border, a faint two-layer shadow | replace |
| Tables | 28 px rows, status dots, coloured edge bars on problem rows | 38 px rows inside a card, tinted rounded status chips with icons, accent bar on the selected row only | replace |
| Status colours | Inaccessible was violet (clashes with indigo) | Inaccessible is teal; changed red, missing amber, unfinished slate-blue, matched and never-verified neutral | replace |
| Buttons and inputs | 6 px radius, 30 px | 8 px radius, 34 px, soft 1 px border, primary filled indigo | refine |
| Typography | Segoe UI everywhere | Segoe UI Variable Text for the UI; Segoe UI Variable Display, semibold, for page titles and card headings | refine |
| Icons | Lucide, recoloured from tokens | Lucide (the reference uses a line set of the same weight) | keep |
| Token system, theme engine, live switching, high contrast, status semantics, icons, delegates, time formatting, capture script, tests | — | — | **keep** and re-skin |

Deliberate departures from the reference, for accessibility and fidelity to the product:

* **Muted text** is slightly darker (light) or lighter (dark) than the mockup's `#727690` / `#7F829B`, which measured 3.5–4.5:1 on some
  surfaces. Every text colour reaches 4.5:1 on every surface it sits on.
* **Input borders** use a stronger line than the mockup's `#CDD0E2` (about 1.5:1). A control that is not identified by a visible label
  (a search box, a combo box) must have a 3:1 boundary. Buttons keep the soft border because their label identifies them.
* **Active navigation item** has an indigo-tinted background as well as the accent bar: the mockup's light rail and its active item
  are both white, which leaves only a 3 px bar and bold text to say where you are.
* **No fabricated features.** The mockup's dashboard, backup status and "last backup" text are not shown: they describe functions
  the application does not have. The sidebar foot reports only what is true (database ready, number of registered files).
* **Page titles use Segoe UI Variable Display**, not Figtree (the mockup's web font). Figtree would have to be bundled as a font
  file; that is a dependency decision for the project owner.

## 2. Palettes

Light — page `#F3F4FA`, rail/card `#FFFFFF`, card-subtle `#F7F8FC`, hover `#F1F2FA`, selected `#E8E6FD`, hairline `#E3E5F0`,
soft border `#CDD0E2`, control border (3:1) `#8A8FA8`, text `#1A1B2E` / `#51546D` / muted `#5F6380`, accent `#4F46E3`
(hover `#4038C9`, pressed `#322BA8`), accent tint `#ECEAFD`, on-accent `#FFFFFF`.

Dark — page `#0F1018`, rail `#13141E`, card `#1A1C29`, card-subtle `#212434`, hover `#222537`, selected `#2A2B5C`, hairline
`#2B2E42`, soft border `#3C4058`, control border `#6F7391`, text `#ECEDF6` / `#A9ACC3` / muted `#9296AF`, accent `#928FFF`
(hover `#ABA9FF`, pressed `#7B77F0`), accent tint `#262657`, on-accent `#0E0D2A`. Dark is its own design (deeper page, lifted cards,
lighter and less saturated accent and statuses), not an inversion.

Status (text, tint on light → dark): Changed `#BE2530`/`#FCE8EA` → `#FF8C95`/`#3D1F27`; Missing `#8F5E0A`/`#FFF1D4` →
`#F4C568`/`#392E16`; Inaccessible `#0B6B87`/`#DDF1F7` → `#70D0EA`/`#153440`; Matched `#51546D`/`#EDEFF6` → `#A9ACC3`/`#252839`;
Never verified and No baseline `#5C6079`/`#EDEFF6` → `#9A9DB5`/`#252839`; Attempt not finished `#4A5CA6`/`#E7EBFA` →
`#9EB1F2`/`#232B4B`; Warning like Missing. **There is no green.** A stored MATCH is history, so it is neutral.

## 3. Structure and navigation

* Left rail: brand mark and name, a LIBRARY group (Registered files, Folder discovery, Verification history), and a foot card with
  the database state. 224 px wide; below 980 px of window width it becomes a 56 px icon rail (labels move to tooltips).
* The page area: breadcrumb (`Library`), the page title (25 px, semibold, Display face), a one-line subtitle, and the page's actions
  at the right (**Select File…**, **Discover Folder…**, and on the Registered files page its one primary action). Content sits in
  cards on the page colour; one card per job.
* **Activity (the fifth page, pulse icon, between Verification history and Backup):** the neutral banner, an optional warning
  bar (events of the session that could not be recorded; older entries that could not be loaded), a toolbar (the count, Refresh
  Activity, Load Older Entries), one card holding the entries table (When as a relative age with the exact time in its tooltip, Event,
  Description, File with the full path in its tooltip, Outcome as a status chip) and, below it, a detail card (event title and
  outcome chip, when, the full message, the path in the selectable wrapping text box, any detail, and **Open run in Verification
  History** only for run entries). Outcomes use the existing chips: recorded and completed are the neutral outlined chip (a record,
  never green), started the plain neutral one, cancelled the muted "unfinished" chip, and aborted, failed and not confirmed the
  warning chip. Loading, nothing recorded yet, unavailable and could-not-be-read each have their own centred state. Read-only: the
  only buttons are Refresh, Load Older and Open run.
* **Backup (the sixth page, archive icon, between Activity and Settings):** a scrolling column of cards. The *Destination* card shows
  the chosen folder in the selectable wrapping text box, a one-line note, a warning bar when it is on the same drive as the database,
  and the buttons **Back up now** (the page's one primary action), Choose Folder… and Refresh. Below it are two list cards of the same
  shape, **Backups** (the destination) and **Safety copies before upgrades** (the local folder beside the database), each with a "found"
  count, a notice for an unavailable folder, a table (Type, Created as a relative age with the exact time in its tooltip, Schema, Size,
  Status chip) that is exactly as tall as its rows, and, when there is anything to show, an "Incomplete or unrecognised" table (file,
  state chip, reason) that is inert. Status chips: *Not validated* is the plain neutral chip, *Valid* and *Valid · older schema* the
  neutral outlined chip (a record, never green), *Invalid* the warning chip, *Validating…* and *Cancelled* the muted one. The last card
  shows the selected entry's full name (wrapping at its hyphens), type, exact time, schema, size and the validation result in words,
  with **Validate**; a finished validation scrolls it into view. Progress and **Cancel** use the operation bar. Read-only apart from the
  destination choice, Back up now and Restore…: no delete, repair or edit control exists. A third list card, **Pre-restore backups**,
  has the same shape. **Restore…** (next to Validate, never the primary button) opens the *restore preview*: a dialog with the
  backup's name and facts, a small grid (current database against this backup: registered files, baselines, runs, results, activity,
  newest run, newest activity), the plain sentences of what restoring replaces (one of them says the request entry does not survive the
  restore), a check box, and **Restore at next start…** (disabled until the box is ticked, never the default) beside **Cancel**
  (the default). The *restore card* sits at the top of the page when there is something to say: a pending request (info, with
  **Cancel restore request**), an applied restore (info, **Dismiss**), a restore that was not applied (warning, **Dismiss** and
  **Try again…**), an uncertain one (error: the database was not opened; **Dismiss** asks for an explicit confirmation) or a damaged
  pending-restore file (warning, no actions). Every sentence is fixed text, never taken from a file. At start-up a small dialog
  (shown only after 0.3 s) says it is waiting for another Hash-Helper (with **Exit**) or shows the restore's progress (with
  **Cancel**, removed once the database is about to be replaced). An *Automatic backups* card sits between Destination and the
  lists: a plain status paragraph (off / on with the interval / last valid automatic backup and when the next is due) and, after an
  attempt, one notice bar: info for a created backup, warning for a skipped or cancelled attempt or a pending restore, error for a
  failed one. Automatic backups appear in the Backups list with the type *Automatic backup*. **Review cleanup…** is a secondary button
  (no icon) beside *Refresh*, enabled when the page is idle and a destination is set; it opens the *Review cleanup* dialog and, when a
  cleanup has run, a result card above Destination (info for completed, warning for cancelled or refused, error for stopped; **Dismiss**).
  The dialog is read-only until confirmed: a title, the rule sentence, the folder, then a progress bar with Cancel while it plans, then a
  warning bar (*Deletion is permanent*), the table of backups to delete (name, type, created, size, age; dates and sizes fit their
  content, names elide in the middle with the full name in the tooltip), a collapsible table of the backups that are kept and why, the
  advisory hint, a confirmation check box and **Delete N backups permanently…** (disabled until ticked, never the default button;
  **Cancel** is). Nothing-to-delete and refused outcomes show one bar and **Close**.
* **Settings (the seventh page, gear icon):** a scrolling column of cards, one per job: *Discovery* (a check box), *Automatic backups* (a check box and an interval drop-down), *Backup cleanup* (two drop-downs: how many newest backups, and the age in days), *Startup* and
  *Appearance* (a drop-down each, with a one-line hint underneath), and a read-only *Storage* card showing the database and settings-file
  paths in the selectable wrapping text box, so a long path never clips. A damaged settings file and a failed save are shown as a
  warning bar at the top of the page; "Saved." appears only when a change really was written. No destructive or reset controls.
* **Operation bar** under the header on every page: the status line and, while something runs, a card with the progress bar and
  Cancel. It is global, so an operation can always be cancelled.
* **Dashboard (the landing page):** the always-visible historical notice, then eight tiles (a status chip, the count at the right,
  one line of definition; four to a row when wide, down to two) and a lower row of a compact **Needs attention** card (at most six
  rows of chip, file and age, with a button that opens the files in Registered files) beside the **latest run** card (stacked below
  1000 px). Recorded results use the neutral and muted chips only: *Matched (recorded)* is the outlined neutral chip, nothing is green,
  and a figure that could not be read shows "—", never 0. The page scrolls when the window is short. The header's actions are the
  existing three.
* **Verification history page:** a one-line info banner, a toolbar (the exact "Showing N runs" count, **Refresh History**, **Load
  Older Runs**), then a master/detail row: a compact runs list (Started, State chip, Files, Saved) at 500 px on the left and the
  selected run on the right, stacked (list above, a third of the height) below 1000 px of page width. The run is a card: title, state
  chip, relative Started / Ended / Files facts (exact times in tooltips), outcome chips, one sentence on how it ended, then the targets
  table, which hides its recorded hash, baseline, path, detail and check time in that order when narrow (the file name's tooltip
  carries them, labelled as recorded history). A short window scrolls the run instead of squeezing it. "Nothing recorded yet",
  "History is unavailable" and "History could not be loaded" are three different empty states; a failure is never drawn as empty.
* **Folder discovery page:** a scan card (folder path, one status line, *Include hidden files*), a one-line info note, then either a
  centred state card (before the first scan, scanning, nothing found, cancelled with nothing found, failed; one optional action) or
  the results: a **registration bar** (a selection bar: the selected count, *Select all eligible*, *Clear*, then the secondary
  *Register without baselines…* and the primary *Register with baselines…*, both disabled until an eligible row is selected) above
  the table card. One eligible row selected uses the single-file review and authorization; two or more use the batch authorization.
  Its *Outcome*, *Registration* and *Batch result* cells are status chips with the neutral *never verified* / *no baseline* styles:
  a registration is never drawn as a match.
  Messages have one job each: the operation bar says the state and the next step, the scan card the facts, the state panel the
  meaning; none repeats another. The table drops *Full path*, then *Accessibility / details*, when it is narrow (the name's tooltip
  carries both), and shows *Batch result* only once there is one.
* **Registered files page:** toolbar (search, status filter, count, refresh) over a table card, with the **file panel** beside it
  (340 px) or, when the page is narrower than 1000 px, below it as a dock that starts folded to one line. The panel is a card with
  two pages chosen by a segmented control at its top: *Selected file* (stored facts about the selected row, chips, whole path and
  baseline, Verify This File) and *Review a file* (the single-file workflow). Switching pages never discards content. An
  accent-tinted **selection bar** appears above the table while rows are selected and holds the count and the bulk actions.

## 4. Controls

| Element | Specification |
|---|---|
| Button | 34 px high, 8 px radius, 1 px soft border, surface fill; hover tint, pressed selected tint; disabled 45 % ink |
| Primary button | Indigo fill, on-accent text, semibold; at most one or two per page |
| Ghost button | Transparent, secondary text; hover tint |
| Input / combo | 34 px, 8 px radius, 1 px control border, 2 px accent border on focus |
| Tabs | Not used for page navigation; the sidebar is |
| Selection bar | Accent-tint fill with a 1 px accent border, 10 px radius; holds the counts and bulk actions (on Folder discovery it is the registration bar and stays visible, with its actions disabled, while nothing eligible is selected) |
| Check box | 16 px box, 4 px radius, 3:1 control border, accent fill with a tick when checked, accent border on hover, 2 px focus ring (drawn from the tokens, so it shows in both themes) |
| Info bar | Card surface with an indigo info icon (neutral/info); tinted for warning and error |
| Empty state | A 44 px circular accent-tint badge with an icon, a title, one sentence |
| Progress | 6 px bar, accent fill on a hairline track; text lives beside it, never inside |
| Focus | Keyboard focus is always visible: 2 px accent border on controls, ring on the current cell |

## 5. Tables

38 px rows, a 30 px header (11.5 px semibold muted text, hairline underline), all inside a card. Hover tints the whole row;
selection tints it with `selected` and puts a 3 px accent bar on its left edge. Status cells show a **chip**: a rounded
rectangle (8 px) in the status tint, a Lucide icon and the status word in the status colour, followed by the rest of the sentence
in muted text. The icon shape and the word are the cues besides colour: Changed (warning triangle), Missing (file with
question mark), Inaccessible (lock), Matched (circle-check, neutral), Never verified (dashed circle), No baseline
(slashed circle), Attempt not finished (clock), Warning (circle-x). Numbers and hashes are monospaced. Times are relative ages ("3 days ago"); the chip's word comes first, then the qualifiers that say a record is old (*historical*, *older than the latest attempt*), then the age, so a narrow column cuts the age and never a qualifier. Exact times are in the tooltip (local time with its UTC offset, then UTC) and, in full, in the file panel and the History details.

## 6. Icons, radius, spacing, depth

Lucide 1.73.0, 1.75 px stroke, 16 px in controls and chips, 18 px in navigation. Radii: 8 (controls, chips), 10 (bars, nav
items), 14 (cards). Spacing on a 4 px grid; page margin 24 px, card padding 16–18 px, gap between cards 16 px. Depth is a
hairline border plus a faint two-layer shadow painted by the card (it is not a graphics effect, so large tables stay fast).

## 7. States

Hover: row/nav/button tint. Pressed: selected tint (accent-pressed on primary). Disabled: muted ink, no hover. Selected: tint plus
accent bar. Focus: always visible, never colour-only on its own surface. Busy: controls disabled, progress card shown.

## 8. Compact windows

Below 980 px of window width the rail collapses to icons. Below 1000 px of page width the file panel becomes a dock under the
table (folded until a file is reviewed). The Registered files table leaves out the registration time first and then the path when
it is too narrow for every column; both stay available in the file panel, and the name's tooltip carries the path while the path
column is hidden. Action rows wrap instead of clipping, and wrapped text (paths, hashes) breaks anywhere so nothing is cut off.

## 9. Themes

System follows Windows live; Light and Dark are session choices (View → Theme). Windows high contrast bypasses all of this and
uses the system's colours.
