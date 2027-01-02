# Status & Warning Language

The web UI and the HUD show state with one visual language: four levels, one set
of colour tokens per level, and a fixed set of components. This document is the
canonical reference. A new element picks a level and an existing component and
uses the tokens; it never introduces a colour, an alpha, a radius or an icon of
its own. That is what keeps the UI from growing a new red for every feature.

If nothing here fits a new element, extend this document in the same change,
with the reasoning, before adding the variant.

## Levels

| Level | Means | Examples |
|---|---|---|
| **Error** | It does not work, and will not until someone acts | Video unreachable, a source over Full HD or 30 fps, a refused save, a missing controller, an OSC binding that can never fire, a marker two stations control, detection or 3D Mouse support unavailable, a power supply under voltage now, an unsupported platform, system actions that can't run (no sudo, missing system permissions), a disk OpenFollow writes to with under 2 GB free |
| **Caution** | It works, with a limitation worth knowing | A feature marked experimental, a marker no station controls, a web UI pin that missed and serves on every interface, an under voltage or throttling since the Pi last started, a disk OpenFollow writes to with under 10 % free |
| **Info** | Nothing is wrong; progress or a fact | Starting, idle, restarting, an update is available, a value Save will correct, a parked marker, a locked surface |
| **Success** | Something just worked, or is healthy | Saved, connected, running, marker added |

A feature that is switched off on purpose is **neutral**, not a level: the grey
chip and the plain grey dot. "Off" is never red.

**Pick the level by consequence, not by mechanism.** An unresolved OSC
placeholder leaves Save usable, but the binding can never fire, so it is an
error. A marker the station does not control inside an OSC binding is also an
error for that binding; the same marker in the marker table, controlled by no
station at all, is a caution. Ask what the operator loses if they ignore it.

## Tokens

Web tokens are CSS custom properties on `:root` in
[`base.tpl`](../openfollow/web/templates/base.tpl). Templates, partials and
scripts use the tokens or the component classes below, never literal colours
or inline `style` colours.

| Token | Error | Caution | Info | Success |
|---|---|---|---|---|
| `--<level>-fill` (box) | `#6b1414` at 80% | `#ff6600` at 38% | `#2664b0` at 20% | `#3d9a60` at 20% |
| `--<level>-border` (box) | `#B02626` | `#ff6600` | `#2664b0` at 50% | `#3d9a60` at 50% |
| `--<level>-chip` (chip fill) | `#6b1414` at 80% | `#9c3e00` at 80% | `#173d6b` at 80% | `#255e3a` at 80% |
| `--<level>-line` (solid line) | `#B02626` | `#ff6600` | `#2664b0` | `#3d9a60` |
| `--<level>-text` (inline text) | `#f44848` | `#ff6600` | `#4f8dd9` | `#5cc98c` |
| `--<level>-mark` (dots) | `#e04848` | none | none | `#5cc98c` |
| `--<level>-mark-muted` (dot centre or ring) | `#e04848` at 40% | none | none | `#5cc98c` at 40% |
| `--error-row` (row tint) | `hsl(2 64% 14%)`, opaque | | | |

Text inside a box, chip or row is the normal off-white `--text`, with the next
step in `--muted`. Never pink, never a tinted text colour on a tinted fill.

Chips use a darker, stronger fill than boxes. At 20% a chip reads almost like
the grey neutral chip, so each chip fill is its level colour darkened to 61%
(the error box's own recipe, `#B02626` to `#6b1414`) at 80%, with a solid
`--<level>-line` border.

Small marks (dots, rings) use the brighter `--<level>-mark` tones, because the
surface colours vanish at dot size on the dark page.

Caution is an orange of its own, never the gold `--accent`: the accent marks the
one commit button, and a warning must read apart from it. Its box is stronger
than info's and success's, a 38% fill with a solid border, so it does not read
muted on the dark page. Text on a solid caution fill is the dark `--bg-deep`,
chosen for contrast (see Contrast); text on the caution box and chip stays
off-white.
[`tests/test_status_language.py`](../tests/test_status_language.py) keeps
the caution line, text and border, and the HUD's caution border, at least 15°
of hue from the accent.

The HUD carries the error level as `COLOR_WARNING_FILL` and
`COLOR_WARNING_BORDER` in
[`overlay_draw_style.py`](../openfollow/runtime/overlay_draw_style.py), the same
`#6b1414` at 80% and `#B02626`. Caution, info and success are `COLOR_CAUTION_*`,
`COLOR_INFO_*` and `COLOR_SUCCESS_*`, each the web chip of its level: fill
`--<level>-chip`, border `--<level>-line`. `STATUS_LEVEL_COLORS` maps a level
name to the three.

### Why the row tint is opaque

The page background is a dark green gradient. A red at low alpha blends with it
to brown: a light red at 12% lands at hue 22°, and alpha tints of `#B02626`
at 10° to 36°. Only a solid colour keeps the error hue (2°), so `--error-row` is
opaque. Do not replace it with an alpha tint.

## Components

### Boxes

One class per level: `.notice.error`, `.notice.warning` (caution), `.notice`
(info), `.notice.success`. Fill, 1px border and icon from the level's tokens;
radius 3px. The icon sits at the left: an off-white warning triangle for
error, an off-white circle with an "i" for caution and info, an off-white
circle with a check for success.

Progress is an info box led by the spinner (`.modal-spinner`, the one the
update dialog turns and the HUD's `draw_spinner` copies) in the sign's place:
`.network-banner-busy`, shown while a slow request runs and hidden when it
answers, or for as long as a camera latency run lasts.

A box says what the station observed on its main line (off-white, 600) and
one next step on its second line (`--muted`, 400). The two never blur into one
sentence.

A box whose next step is an address the operator opens on a phone (a missing
optional package's install article) carries that link's QR code at its right
(`.qr-notice`), hidden below 600px like the support card's.

The dialog and diagnostics errors, the Media Gallery error, the network
result, the Detection progress and result, the camera latency progress and
result, the Status & Diagnostics warnings and the NDI box are all one of these four.
Do not add an inline-styled box.

A box that a poll re-renders must not carry `role="alert"`: every swap inserts
it again, and a screen reader announces it again. `hx-preserve` does not help,
because htmx moves the preserved node out of the page and back in. Either the
poll answers 204 while what it shows is unchanged (the 3D Mouse section), or
the box has no role and an announcer outside the swap speaks it (Status &
Diagnostics, `web/live_alerts.py`). The Storage box's own poll carries its
announcer out of band, only when the text changed since the key the page sent.

The box for a station that answers nothing (`#station-silent`, every page) sticks
to the top of the window, so it covers what scrolls under it: the error fill over
an opaque base. It is hidden while the station answers, and while it shows, every
status chip on the page takes the neutral colours: a last known "Running" is no
longer a success.

### Status chips

`.stat-chip` with `.off` (error), `.warn` (caution), `.info`, `.ok` (success),
or no modifier for neutral. Pill-shaped, uppercase, `--<level>-chip` fill,
solid `--<level>-line` border, off-white text, **no icon**. "Starting" and
"Idle" are info; "Off" is neutral. The OSC diagnostics health pill and the
Experimental badge (caution) are chips too, and so are the state words in a
table row: "Conflict" (error) and "Not controlled" (caution) in the marker
catalog, and "Not connected" / "Interface down" (error) in the Network
Interface Assignment Address column for a function that cannot send, and in a
Station Network row "Web UI not answering" and "Not checked" (caution) and
"Not heard" (error), each followed by what the check saw; a
labelled adapter that is not plugged in reads "Not connected" in the neutral
chip on the Network Interface card, where nothing is failing. The Clock row
names the time source in the success chip, "Not synced" in the neutral one, and
turns to caution, followed by the reason, while the clock is wrong and could
not be set. A row places a chip, it never restyles one.

### Small row pills

Free text inside a row, like the OSC binding fault pill's list of reasons:
chip colours, radius 0.2rem, 0.7rem mixed-case text. A state word is a chip,
never a row pill. The footer's "Update available: v0.4.4" is one too, in the
info chip colours.

The one state word that is a row pill is the Controller Slots state, which
shares a line with the controller's kind: "Connected", "Reserved" and "Empty" in the
neutral chip colours, "Missing" in the error chip colours. The notes under a
controller's name are caution row pills where they affect control ("Buttons not
recognised", "Button map is for another model"); "Can't identify" is a fact,
not a fault, and is plain `--muted` text. An OSC binding whose trigger shares
its input with a gamepad or keyboard action carries a caution row pill naming
that action in its summary. A MIDI fader strip whose fader has not picked up the
stored value carries a "not picked up" caution row pill under its value: moving
the fader changes nothing until it crosses that value. Caution text would miss
AA over a light fader tint; the pill holds it over every one. A Station Network
row for a station on another version carries a caution row pill after its name,
"Version 0.5.0": pushing settings between versions is not supported.

### Park

A parked marker is a fact, not a fault, so its **P** is the info level
everywhere it appears. It is square, not a pill: one letter, centred by the box.

| Element | Look |
|---|---|
| The P toggle in Marker Control & Visibility (`.park-toggle`, a `<button aria-pressed>`) | Off: the neutral grey of the This Station toggle beside it. On: `--info-line` fill and border, off-white `--text`. Dimmed and inert unless the row is View & Control |
| The P after a parked slot's marker in Controller Slots (`.park-badge`) | The info chip: `--info-chip` fill, 1px `--info-line` border, off-white text, radius 0.2rem |
| The P on a parked marker's card on the Operator Screen | `COLOR_INFO_FILL` and `COLOR_INFO_BORDER`, off-white text, `ROW_RADIUS`, right of the `C1` badge |

### Surface Lock

A locked surface is a choice the operator made, not a fault, so it is the info
level wherever it appears. The lock takes the "i" sign's place.

| Element | Look |
|---|---|
| The banner on every page (`.notice.surface-lock-banner`) | The info box, led by the off-white lock (`--lock-sign`), what is locked on the main line and its Unlock button at the right |
| The lock after "(this station)" in the station list (`.peer-lock`) | `--info-text`, beside this station only; other stations carry none |
| The Operator Screen while locked (`draw_surface_lock`) | The picture under `COLOR_LOCK_SCRIM`, a large off-white lock and "SURFACE LOCKED" in the centre; while an unlock hold runs, a ring around the lock in `COLOR_LOCK_RING_TRACK` that fills in `COLOR_ACCENT` |

### OSC placeholder pills

| Token state | Look |
|---|---|
| Valid placeholder | `--success-fill` fill, `--success-border` border, `--success-text` text |
| Unresolved (the binding cannot fire) | `--error-row` fill, `--error-line` border, off-white text |
| Not a placeholder (sent as literal text) | No pill: plain off-white text with a `--error-text` wavy underline |

The gold accent is never a state colour. A `:cN` controller reference is only
checked while running, so it never shows as unresolved.

### Pill labels

Every chip and pill centres its label on the cap height. The page falls back to
the system font, whose line box sits a label up to 2px high, so a pill sets only
`--pill-pad-y` and its inline padding, and the shared pill rule at the end of
`base.tpl`'s style trims the line box (`text-box: trim-both cap alphabetic`) and
recomputes the vertical padding so the pill keeps its size. A new pill joins
that rule's selector list. Never give a pill its own vertical padding or
`display: flex`: the trim does not apply to a flex box.

### State dots

Online, on, healthy and their failures, on the web (OSC bindings, the station
list, the controller activity dot):

| State | Look |
|---|---|
| On / online / in use | 10px `--success-mark` centre, 2px `--success-mark-muted` border |
| Broken / offline | 8px `--error-mark-muted` centre, 3px solid `--error-mark` border |
| Off / idle | The plain 0.55rem `--muted` dot |

Both coloured dots are 14px outside. Use whole-pixel borders (a fractional one
rounds down at 1x and the two drift apart), `background-clip: content-box` (or
the fill shows through the translucent border and the muted ring vanishes),
and a -2.6px margin so names stay aligned with the grey dot.

### Tables

Every table is `.data-table`: text at the row buttons' size (`--btn-font-sm`),
cells vertically centred, headers muted and semi-bold at that size, rows divided
by `--border-soft`. A row's actions sit in `td.row-actions` at the right edge,
as small buttons. A table sets none of this itself; the chips and row pills in
it keep their own size. [`tests/test_web_tables.py`](../tests/test_web_tables.py)
holds the line.

### Table rows

| Row | Look |
|---|---|
| A fault row (missing controller slot, marker conflict) | `--error-row` tint, the state in error colours, no outline |
| Station list: this station | Info box colours: `--info-fill` and `--info-border` |
| Station list: its web UI answers, or its first check is running | Success box colours, how fast it answered in `--muted` |
| Station list: heard, but its web UI does not answer or may not be checked | Caution box colours: `--caution-fill` and `--caution-border` |
| Station list: no longer heard (kept for 30 minutes) | `--error-row` tint with an `--error-line` border; never faded |
| A broken OSC binding | `--error-line` outline, no fill |
| An OSC binding marker the station does not control | Red `--error-mark` dot, `--error-text` text |
| A settings backup the station cannot restore (written by a newer version) | Its cells in `--muted`, its Restore button disabled, and under the version the reason in `--caution-text` (`.backup-note`), no fill |

### Borders and flashes

| Element | Look |
|---|---|
| A traced Lens line that does not fit the others (Setup Wizard) | `--caution-line` stroke over a 16 px `--caution-line` glow at 40%, its number a `--caution-line` pill reading `! N` in `--bg-deep`; a fitting one is the accent with no glow and a plain number, its predicted curve `--success-line` |
| A pin that disagrees with the other points (Setup Wizard) | `--caution-line` stroke on its dot; where the solved camera sees each point, a `--success-mark` ring |
| Failed / successful save | 2px ring for 0.55 s in `--error-line` / `--success-line` |
| Invalid field, a control marked unresolved, or a binding another field took | `--error-line` border plus a 1px `--error-line` shadow |
| An OSC trigger on an input a gamepad or keyboard action also uses | `--caution-line` border plus a 1px `--caution-line` shadow |
| A zone with a fault (Zone Editor plan and Camera view) | Its label on `--error-fill` with a 1px `--error-border` edge and off-white `--text`, naming the first fault; outline and fill unchanged. Above the tabs, every fault in the OSC binding fault chip (`.osc-binding-fault`); under the field to fix, a `field-warn-msg` line, never `aria-invalid` |
| A zone that does nothing (Zone Editor) | Neutral, not a level: dashed outline at 45%, a faint fill, the label in `--muted` with a 1px `--border` edge reading "Not used"; "OSC off" in the same grey while Trigger Zones is off |

### Graded meter

A measurement that has a quality rather than a state, such as the Setup
Wizard's lens coverage, shows it as five segments (`.wizard-meter`, each
segment a `.wizard-meter-seg`). The filled segments count the grade, one to
five, and take the line colour of the level that grade belongs to; the empty
ones stay the neutral `--border-soft`. The five grades map to three levels:

| Grade | Filled | Level |
|---|---|---|
| low, medium | 1, 2 | Caution (`--caution-line`) |
| okay | 3 | Info (`--info-line`) |
| good, excellent | 4, 5 | Success (`--success-line`) |

The meter sits inside a box or next to a value and never stands in for the
word: the grade is written out beside it, and the box it leads takes the same
level. A meter is never red, because a poor grade is a limitation, not a fault;
the one thing it measures still works.

### Inline text

Error, caution, info and success text take their `--<level>-text`, keeping the
weight and size of the element. Inline error text has no icon. Inline
confirmations lead with the success sign in `--success-text` (a filled green
circle with the check cut out).

A binding edit that takes an input from another field notes it in both: info
text on the field that took it, error text (`.field-warn-msg`, which leaves Save
open) on the field that lost it, whose action does nothing until it is bound
again. A caution under an OSC trigger (`.field-caution-msg`) names the action
that fires on the same press.

How the latest Pin here ended is a line under the Controller Slots table: a
pin is an inline confirmation, a controller that can't be pinned is error
text, a timeout is plain `--muted` text. While it waits, the armed row's
countdown is info text.

A failed save is a red line under the form's actions, what the station
observed plus one next step, next to the red ring. It is not a box and never a
toast.

A change that went through with something worth knowing about it (an import
or a restore to defaults for which no backup could be made) is a caution toast
on the page the change reloaded to, in place of its confirmation.

### Pushed settings

Settings another station pushed here are an info box in a locked dialog on
every page (`base.tpl`'s pushed-settings poll): the box says they are already
applied, a list below names each push, and a push for which no backup could be
made carries a caution line (`.field-caution-msg`), the same sentence as the
toast: "No backup was made. Details in Logs." Its one button removes the
warning; it is not a confirmation, because nothing waits on it.

### Toast

The toast confirms: success fill and border over the opaque dark base,
off-white text, led by the success sign. A change that went through with
something worth knowing about it takes the caution fill and border instead, led
by the "i" sign (`.toast-caution`). It stays 10 seconds, a new toast restarts
the time, and a click closes it. A failure never uses the toast.

### Destructive actions

Delete, Discard, Forget, Import, Restore Defaults and Restart are not states, but
red already means "stop or lose something", so they take the error red rather than
a second, paler one. Only the control that makes the change is red: a dialog's
confirm, or a control that acts at once. One that only opens the question is not
destructive and keeps its normal style (**Import Configuration…**, **Restore
Defaults** in the Configuration Backup & Import section).

| Control | Look |
|---|---|
| Danger button (`button.danger`, `.btn-danger`, a dialog's confirm) | Outline: `--error-text` text on a `--error-line` border |
| Text-only delete (Templates dialog, Detection Masks, Media Gallery ×) | `--error-text` |
| Any of them under the pointer | `--error-row` fill; a disabled one does not react |

### Confirmation

A question before an action is asked in OpenFollow's own modal, never the
browser's `confirm()`, `alert()` or `prompt()`. The browser's dialog is titled
with the station's address, has no danger button, and once a browser has muted
a page's dialogs it answers "no" without showing anything, so the action
silently never happens.

- The title asks about the action ("Delete zone?"), the text says what it
  costs, and the buttons are Cancel and one named after the action ("Delete",
  "Restart"), never "OK".
- A destructive action (above) confirms with the danger button.
- Esc, the close button and the backdrop cancel.
- A script awaits `modalConfirm({title, message, confirmLabel, danger})` from
  `base.tpl`. An `hx-confirm` goes through the same modal: it names its button
  with `data-confirm-label` and its title with `data-confirm-title`, and a
  destructive one adds `data-confirm-danger`.

[`tests/test_save_feedback.py`](../tests/test_save_feedback.py) fails a native
dialog, an `hx-confirm` without a named button, and a destructive confirm
without the danger button.

### Selection and drawings

Selection is the accent, never a level colour: the selected Media Gallery tile,
the active Setup Wizard step and the selected Detection Mask take a gold border
on `--accent-soft`. A finished Setup Wizard step is `--success-text`. A
checked choice tile takes the solid accent, so a caution note inside it takes
the tile's own dark ink while it is checked.

Drawings use the text tones: the Setup Wizard's axes keep X red, Y green,
Z blue as `#f44848`, `#5cc98c` and `#4f8dd9`, labels at full strength and lines at
their own alpha; drawn Detection Mask shapes are `--success-mark`, and the
first corner of one being drawn is the accent. A drawing sets these as SVG
attributes, so it spells the token's value.

### HUD

- Error status rows, the Settings ERROR box, the bottom-left panel in a failure
  state and the marker card of a missing controller, or of a marker another
  station controls too, use the error fill and border. The marker card keeps
  its marker-coloured border.
- Error status rows and the ERROR box lead with the off-white warning sign
  (`draw_warning_sign`).
- The Settings ERROR box says what was observed on its main line (off-white,
  bold) and one next step under it (muted), as the web's box. A banner the
  menu opened with brings its own step (`action=` beside `banner=`) or none;
  the video failure's step stands only under the video failure.
- An unsupported platform is an ERROR box of its own, under the live fault's,
  and a top-right error row after every live fault's; neither turns the
  bottom-left panel red.
- The Settings info box sits below the station card, under the ERROR box when
  one shows, in the info fill and border (`COLOR_INFO_FILL` /
  `COLOR_INFO_BORDER`), led by the off-white "i" (`draw_level_sign`). It names
  the connected controllers that drive no marker by kind and as the marker
  cards do ("Gamepad C2 is connected but drives no marker.", "Gamepad C2 and
  3D Mouse C3 are connected but drive no marker.").
- A fault's sentence is a top-right status row, whatever raised it (a video
  failure, a source over Full HD or 30 fps, a missing controller, an output whose interface has no address or
  whose sends keep failing, a marker another station controls too).
  The bottom-left panel only turns red; it never carries the sentence. Status &
  Diagnostics shows the same network rows as error boxes in its This Station
  panel, each with its next step.
- A status row takes its level's chip colours from `STATUS_LEVEL_COLORS`,
  led by its level's off-white sign (`draw_level_sign`): the warning sign for
  an error, the "i" for caution and info, the off-white check for a success
  ("Diagnostics saved to …", "Video recovered" for 10 s after a lost source
  returns). A level the HUD does not know draws as an
  error. Rows are listed gravest first, each level in the order raised, so a
  notice held until someone acts never pushes a fault out of sight. The "+N
  more" row takes the gravest level among the rows it hides, in the order
  error, caution, info, success.
- Every status row wraps at a space onto a second line and is cut with an
  ellipsis only past it, whatever wrote it; the sign sits centred on a
  two-line row. A row naming an interface by label and name ("OTP output:
  Lighting backup (enx00e04c68a1f2) is not connected") otherwise lost the part
  that says what is wrong.
- An output stops being a show output the moment its interface loses its
  address, so its error row appears on the first poll that finds no address.
  Only stopping the output waits out the gap an Apply or Renew leaves. A
  rebind or stop that fails names the interface and the failure in that row
  instead, until a later outage of that interface takes the row back. A
  sender whose sends keep failing while its interface is up (each OSC
  destination in use is one) gets its own row once a failure lands a second
  after the first, and keeps it until sends have gone out for a second (an
  OSC destination: a second after one good send, `send_health.py`); on macOS every sender refused the way a denied Local
  Network permission refuses them shares one row, saying macOS refuses the
  station's sends, with the permission in its next step. The HUD shows no
  next step and its operator is at that station, so its row names the
  permission itself ("macOS refuses network sends – check Local Network").
- Status rows show faults, progress and results. Two caution rows: the touch
  remote's ("Web remote holds marker 2"), shown while a touch remote holds
  markers, which other input then leaves alone; and "PSN axes differ: Truss",
  shown while another station whose PSN meets this one's sends on other axes (a
  beacon naming none counts as the default axes), since the two read each
  other's markers wrong. Any other limitation worth knowing lives on
  the web UI and the on-screen Network screen.
- The markers this station controls that another station controls too are
  one error row for all of them: "Control conflict: Marker 3 (Lead)" for one,
  "Control conflict: Markers 3, 4, 5" for several, cut with "…" so it stays on
  one line. Each of those markers' cards turns red.
- An operator-message card the station makes itself, such as the camera
  latency test's "Latency test about to start", may carry a headline bar: the
  bar marker cards carry, in a level's chip fill (`--caution-chip` /
  `COLOR_CAUTION_FILL` here) with off-white text, like a HUD status row. A
  warning the station raises reads as a warning, not as a cue someone sent; a
  card from OSC never carries one.
- While the display holds a lost source's last picture, the same card at 1.8
  times its size (never smaller than the station's own cards) leads the top
  edge, centred: an error bar "LIVE VIDEO LOST: SHOWING LAST RECEIVED IMAGE"
  and one muted line naming the bound Settings key and button as keycaps
  ("Press M / Back to open video source menu"), left out under the Surface
  Lock. After a switch to another source the picture and card stay until that
  source's first image, with a muted line above the keys: "Waiting for the
  first image from the new source". It has no countdown and cannot be
  dismissed; the cards at the top edge move in below it.
- Settings another station pushed here are an info row naming the newest push
  ("Settings pushed from Stage Left (+1 more)"), held until the warning is
  removed, on the web UI or from the Settings menu, whose first entry is
  Remove Pushed Settings Warning while one was pending when it opened.
- The on-screen Network screen: a notice is a row in its level's fill and border,
  led by its sign (`draw_level_sign`), its text wrapped rather than cut. An
  interface pill that names a state takes its level's chip colours (a link-local
  address is an error, worded `fallback` when DHCP gave it and `link-local` when it
  was set by hand, an interface the web UI does not answer on is info); how
  the address was come by, no address at all, and a labelled adapter that is
  not plugged in (`not connected`) are the neutral grey. An
  action's result line takes its level; a confirmation is a success row, led by
  the off-white check, as the web's success box.
- That local marker control is paused while the Settings Menu is open is plain
  text at the end of the menus' key list, under a divider, in the list's own
  font and color. It holds whenever that list shows, so it reads as help, not as
  a status: no level, box or sign.
- The export screen (Export Diagnostics File for Support): while the export
  runs, the spinner leads what it is doing, straight on the panel as the web's
  progress dialog. Its result is a box in its level's fill and border, a saved
  file success and a failure error, led by its sign: what happened on the main
  line (off-white, bold) and the one next step under it (muted), as the web's
  result box. Both wrap at a space and are cut only past two lines.
- An offline marker shows an off-white disc with a cut-out cross.
- A parked marker's card carries the info-level **P** beside its controller
  badge (see Park above); the card is otherwise unchanged.
- The online dot uses the success mark (`COLOR_OK`, `#5cc98c`). A
  confirmation drawn straight on a panel, such as "Detection Complete!",
  leads with the green success sign (`draw_success_sign`); one in a row of its
  level's fill (a status row, the Network screen's result line, the export
  screen's result) leads with the off-white check instead.
- Text uses the HUD's normal colours, never a red or pink text. A notice that
  is neither a fault nor a state, like the About screen's safety line, is
  plain bold off-white.

## Not a status: Support OpenFollow

The request for contributions (the Welcome step after an update, About, the Operator Screen's
Settings) shows no state, so it takes no level. It carries the website's
Support OpenFollow edge, so it is the same object on both:

| Token / constant | Value | Use |
|---|---|---|
| `--support-border` / `COLOR_SUPPORT_BORDER` | `#ffbc00` at 60% | 1.5px dashed edge; radius 3px on the web, `PANEL_RADIUS` on the Operator Screen |
| `--surface` | | Card fill |
| `--accent` / `COLOR_ACCENT` | | The heart and the "Support OpenFollow" label only |
| `--qr-light` / `--qr-dark` | `#ffffff` / `#000000` | The QR field and modules |

The edge is gold, but it can't pass for a caution box: a caution box has a
solid orange border, an orange fill and the "i" sign, while this card is
dashed, takes the neutral `--surface` fill and leads with a heart. Never give
it a level's fill, a solid border or a status sign. Its text makes no claim
that could go stale on a station that never updates.

## Not a status: gamepad button symbols

The PlayStation face buttons (Cross, Circle, Square, Triangle) and the Xbox
View and Menu buttons are names, not states, so they take no level. They are
drawn from one geometry in `button_names.SYMBOL_SHAPES`, never from a font:
outline strokes on a one-em square sitting on the baseline, in the colour of
the text around them (`currentColor` on the web, the text's source on the
HUD), at a stroke close to the text's stem. They appear only where a button
is named (the Operator Screen's help, key hints and Button Detection Wizard,
the gamepad section's detection table and binding notes, the on-device
footer's `<kbd>`, the help drawer),
always with the word for screen readers, and never as a status sign, in a
chip or in a level's colour.

## Corner radius

- **Web boxes:** 3px, every level and every box.
- **Chips and pills:** fully rounded. Small row pills: 0.2rem.
- **HUD:** named per nesting level in `overlay_draw_style.py`:
  - `MODAL_RADIUS` (14) for the frame around full-screen menus such as Settings.
  - `PANEL_RADIUS` (6) for panels, cards, message cards and badge rows.
  - `ROW_RADIUS` (4) for rows inside a panel, and for a pill inside a row.
  - Progress bars keep their own 2.5 and 3.

An inner corner is never rounder than its container.

## Contrast

Text passes WCAG AA (4.5 : 1) against the background it actually sits on,
within the known limits at the end of this list. Measure the rendered pixel,
not the token: a translucent fill changes with whatever is under it. On the web
UI the figures are for a `.section` anywhere over the page's fade and for a
dialog (`--bg-soft`). The numbers that set the tokens:

- Red text passes only near full saturation. In a section, pure `#ff0000`
  reaches only 4.3 to 4.5 : 1, so the error text is `#f44848` (4.8 to 5.0 : 1),
  not the dot's `#e04848` (4.3 to 4.4 : 1).
- Text on a red fill is off-white (15 : 1), not red (4.7 : 1).
- Caution text `#ff6600` reads 5.7 to 6.1 : 1. Off-white reads at least
  8.5 : 1 on the caution box and 7.7 : 1 on the caution chip. The caution box's
  muted second line (`.notice-sub`) reads 5.0 : 1 in a section and 4.9 : 1 in a
  dialog.
- Text on a solid caution fill is the dark `--bg-deep` (6.6 : 1); off-white
  reaches only 2.7 : 1 there.
- The tightest web pairing is error text in a dialog, 4.7 : 1; info text reads
  4.9 : 1 there.
- On the HUD, a status row's 80% chip lets the video through. Off-white on the
  caution chip reads 8.2 : 1 over black and 5.8 : 1 over mid grey, but only
  4.0 : 1 over pure white video (success 4.3 : 1); error and info hold AA over
  any frame. This is a known limit of the translucent row.

## Adding or changing an element

1. Pick the level by consequence.
2. Pick an existing component. If none fits, extend this document first.
3. Use the tokens and component classes. No literal colours, alphas or radii
   in templates, partials or scripts.
4. Never: a pink or light red, a low-alpha red on the page, the gold accent for
   a state, an icon in a chip, a toast for a failure, a new corner radius, a
   browser dialog.
5. Check the contrast of every text on its real background.
6. Compare variants rendered together in one image on a flat background. Two
   separate screenshots sit on different parts of the page gradient and cannot
   be compared.

[`tests/test_status_language.py`](../tests/test_status_language.py) holds the
line: each `:root` token must match the table above, a rule for a status class
may use only tokens and neutral greys, and the retired one-off colours stay
out of the markup. Add a new status class to its selector list.
