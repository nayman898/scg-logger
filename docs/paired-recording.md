# Recording with VCM Scanner

Open **Run.cmd**, select the SCG-1 adapter, and connect VCM Scanner to the
vehicle using your usual channel profile. Save and close any previous Scanner
log before starting.

- **Start both** (`Ctrl+Shift+R`) checks Scanner, starts SCG acquisition, waits
  for the first valid SCG sample, then starts Scanner recording.
- **Stop both & export** (`Ctrl+Shift+E`) stops both recorders, saves the
  Scanner HPL, and exports both CSVs.
- **Open session folder** opens the folder containing the current recording.
- **Recheck channels** retries a blocked readiness check without restarting,
  stopping, or changing either recorder's profile.

## Channel readiness

After both recorders start, the dashboard shows **Setup capture**. This preserves
startup data while it checks every row of Scanner's configured Channels grid.
It requires three complete snapshots, normally two seconds apart, plus recent
valid SCG samples before marking an official test window. Zero RPM and constant
states such as No are valid populated readings; they need not change to pass.
Some values may require an engine start before they can populate. Readiness is
about data availability, not engine temperature or permission to operate a vehicle.

Missing values are listed by name. Checks stop after a 60-second admission limit;
capture continues, with no official window. Resolve the channel problem and use
**Recheck channels**, or stop/export the setup capture. The app never restarts
Scanner, changes channels or clears a recording automatically to populate data.

During an official window, a read-only check runs about every five seconds. If a
field disappears, the window closes and admission checks resume. Recovery opens
another window after three complete checks. All underlying recordings continue
in the same files. A timeout again requires manual recheck. Stop & export remains
available throughout. Checks run in a disposable process with a six-second limit.

Displayed values cannot prove that an unchanged sensor value is fresh: Scanner's
UI does not expose a per-field update timestamp. A channel name and visible value
are therefore provisional evidence. After export, the app independently audits
the actual VCM CSV for missing columns, fields that never populated, malformed
rows and blanks after the first complete row. Failed or unavailable audit results
mark the session partial rather than claiming complete data.

The manifest stores expected channel names, readiness results, and host UTC/
monotonic official-window markers. `vcm-coverage.json` stores actual CSV counts
and its first complete row's file offset. Host readiness markers and CSV offsets
are separate clock evidence, not an assumed exact alignment. CSV export retains
the entire capture, including setup; it is not cropped to the marked windows.
An official marker does not certify sensor accuracy or synchronization.

Code updates do not hot-reload this behavior into an already running dashboard.
Finish/save any existing session before reopening the app to use a new version.

The shortcuts work while an SCG Logger window has focus. The buttons perform
the same actions. VCM Scanner must already be running and connected; the app
uses its existing channels and layout. Leave Scanner open through export and
avoid opening other Scanner dialogs during a paired recording.

Each run gets a new `sessions/paired-<date>-<time>-<id>/` folder:

| File | Contents |
| --- | --- |
| `scg.sqlite` | Original SCG samples, raw bytes, gaps, and connection events |
| `scg.csv` | Exported SCG data |
| `vcm.hpl` | Native Scanner recording |
| `vcm.csv` | Scanner's entire-log CSV export, with gap interpolation disabled |
| `session.json` | Action timestamps, export status, and any errors or missing files |
| `vcm-coverage.json` | Exported channel population audit and first complete CSV offset |

Both recorders receive commands from one button, but they have independent
sampling clocks. SCG begins slightly earlier so it covers the Scanner start.
The manifest records host UTC action times and acknowledgments; it does not
claim exact sample alignment. Check alignment and drift before comparing
individual events across the two CSVs.

If a device disconnects, SCG's existing recovery continues in the same database.
If SCG recording ends completely, the paired workflow stops Scanner and saves
what is available. A failed or unconfirmed operation marks the session `partial`.
An unconfirmed Scanner stop prevents automatic Scanner export; finish saving
that log in Scanner. SCG data can still be exported from its database.

Scanner automation runs in a separate process with a 90-second limit. A stuck
Scanner dialog leaves the dashboard responsive. The helper targets the Scanner
process chosen at start and never sends global keystrokes. Its commands are
limited to recording, saving, exporting, and read-only channel-grid checks.

## Scanner filename workaround

On the tested VCM Scanner Beta, setting the filename field's text directly can
show a full path without updating the filename Scanner actually saves. Typing
or editing a character makes the dialog recognize the change. The helper sends
character-edit events to the dialog's filename field, then presses Enter there.
It verifies that the requested file exists and the save dialog has closed. It
never accepts an overwrite confirmation.

## Validation

The coordinator has automated checks for startup failures, stop ordering,
cancellation during start, helper failure, and partial exports. The helper is
also checked locally against the installed Scanner using an existing saved log.
The vehicle-connected check on 2026-10-27 successfully started both recorders,
stopped them, and saved the native files, both CSVs, and a complete manifest.
Saved-log export checks also reproduced the original HPL and CSV byte for byte.
These checks do not establish sample alignment or live channel quality on a drive.

Scanner may briefly replace its menus during start and stop. The helper
rediscovers those controls until the action deadline rather than treating the
first missing menu as a failed start. The test suite also checks stopping while
a start fails, preserving SCG data after helper failures, and manifest write errors.

HP Tuners documents Scanner's start, stop, and native save operations in its
[scanning procedure](https://support.hptuners.com/support/solutions/articles/153000101003-scanning-procedure).
# Tune labels

**Start both** (or Ctrl+Shift+R) asks for the tune version before either
recorder starts, for example `v012`. The previous label is suggested; check it
for this recording. Accept a blank value if unknown, or Cancel to start nothing.
The label is included in the session folder name, such as
`paired-20261028-120000-a1b2c3d4-v012`. Characters unsuitable for a folder name
are replaced there; the original label is preserved in metadata.

**Stop both & export** uses the label captured at start without another prompt,
including when stopping by closing the application.

The paired `session.json` stores `tune_version` and identifies it as user-reported.
The SCG CSV includes a `tune_version` column on every row, including gaps. The
manifest associates that label with both the VCM and SCG files. VCM exports and
native recordings are preserved without rewriting their contents.

**Export saved session to CSV** also asks for a tune label; Cancel cancels that
export, while accepting a blank value exports with an empty label. Standalone
labels belong to the exported CSV and do not alter the source SQLite recording.
The command line accepts `export SESSION CSV --tune-version v012` too.

